#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include "kotletka_coordinator_backend.h"

#include <algorithm>
#include <atomic>
#include <charconv>
#include <chrono>
#include <condition_variable>
#include <deque>
#include <limits>
#include <mutex>
#include <sstream>
#include <thread>
#include <unordered_map>
#include <unordered_set>
#include <utility>

namespace kotletka
{
    namespace
    {
        constexpr std::size_t MaximumProtocolLineBytes = 1024 * 1024;
        constexpr std::size_t MaximumPendingWrites = 1024;
        constexpr std::size_t MaximumSnapshotRows = 256;
        constexpr std::size_t MaximumPlanRows = 256;
        constexpr std::size_t MaximumStderrTailCharacters = 2048;

        std::wstring Utf8ToWide(const std::string& value)
        {
            if (value.empty()) return L"";
            const int length = MultiByteToWideChar(
                CP_UTF8, MB_ERR_INVALID_CHARS, value.data(),
                static_cast<int>(value.size()), nullptr, 0);
            if (length <= 0) return L"";
            std::wstring result(static_cast<std::size_t>(length), L'\0');
            MultiByteToWideChar(
                CP_UTF8, MB_ERR_INVALID_CHARS, value.data(),
                static_cast<int>(value.size()), result.data(), length);
            return result;
        }

        std::string WideToUtf8(const std::wstring& value)
        {
            if (value.empty()) return "";
            const int length = WideCharToMultiByte(
                CP_UTF8, WC_ERR_INVALID_CHARS, value.data(),
                static_cast<int>(value.size()), nullptr, 0, nullptr, nullptr);
            if (length <= 0) return "";
            std::string result(static_cast<std::size_t>(length), '\0');
            WideCharToMultiByte(
                CP_UTF8, WC_ERR_INVALID_CHARS, value.data(),
                static_cast<int>(value.size()), result.data(), length,
                nullptr, nullptr);
            return result;
        }

        int HexValue(char character)
        {
            if (character >= '0' && character <= '9') return character - '0';
            if (character >= 'A' && character <= 'F') return character - 'A' + 10;
            if (character >= 'a' && character <= 'f') return character - 'a' + 10;
            return -1;
        }

        std::wstring DecodeField(const std::string& value)
        {
            std::string bytes;
            bytes.reserve(value.size());
            for (std::size_t index = 0; index < value.size(); ++index)
            {
                if (value[index] == '%' && index + 2 < value.size())
                {
                    const int high = HexValue(value[index + 1]);
                    const int low = HexValue(value[index + 2]);
                    if (high >= 0 && low >= 0)
                    {
                        bytes.push_back(static_cast<char>((high << 4) | low));
                        index += 2;
                        continue;
                    }
                }
                bytes.push_back(value[index]);
            }
            return Utf8ToWide(bytes);
        }

        std::string EncodeField(const std::wstring& value)
        {
            static constexpr char hex[] = "0123456789ABCDEF";
            const std::string bytes = WideToUtf8(value);
            std::string result;
            result.reserve(bytes.size() * 3);
            for (unsigned char byte : bytes)
            {
                const bool safe = (byte >= 'A' && byte <= 'Z')
                    || (byte >= 'a' && byte <= 'z')
                    || (byte >= '0' && byte <= '9')
                    || byte == '-' || byte == '_' || byte == '.' || byte == '~';
                if (safe)
                {
                    result.push_back(static_cast<char>(byte));
                }
                else
                {
                    result.push_back('%');
                    result.push_back(hex[byte >> 4]);
                    result.push_back(hex[byte & 0x0F]);
                }
            }
            return result;
        }

        std::vector<std::string> Split(const std::string& value, char delimiter)
        {
            std::vector<std::string> result;
            std::size_t start{};
            while (start <= value.size())
            {
                const std::size_t end = value.find(delimiter, start);
                result.push_back(value.substr(
                    start,
                    end == std::string::npos ? std::string::npos : end - start));
                if (end == std::string::npos) break;
                start = end + 1;
            }
            return result;
        }

        bool ParseInteger(const std::wstring& value, long long& result)
        {
            if (value.empty()) return false;
            wchar_t* end{};
            errno = 0;
            const long long parsed = _wcstoi64(value.c_str(), &end, 10);
            if (errno != 0 || end == value.c_str() || *end != L'\0') return false;
            result = parsed;
            return true;
        }

        bool FitsInt(long long value)
        {
            return value >= std::numeric_limits<int>::min()
                && value <= std::numeric_limits<int>::max();
        }

        std::wstring QuoteCommandArgument(const std::wstring& value)
        {
            std::wstring result = L"\"";
            unsigned slashes{};
            for (wchar_t character : value)
            {
                if (character == L'\\')
                {
                    ++slashes;
                    continue;
                }
                if (character == L'\"')
                {
                    result.append(slashes * 2 + 1, L'\\');
                    result.push_back(character);
                    slashes = 0;
                    continue;
                }
                result.append(slashes, L'\\');
                slashes = 0;
                result.push_back(character);
            }
            result.append(slashes * 2, L'\\');
            result.push_back(L'\"');
            return result;
        }

        std::wstring ModuleDirectory()
        {
            constexpr wchar_t runtimeDirectoryEnvironment[] =
                L"KOTLETKA_COORDINATOR_RUNTIME_DIRECTORY";
            std::vector<wchar_t> configured(32768, L'\0');
            const DWORD configuredLength = GetEnvironmentVariableW(
                runtimeDirectoryEnvironment,
                configured.data(),
                static_cast<DWORD>(configured.size()));
            if (configuredLength > 0
                && static_cast<std::size_t>(configuredLength) < configured.size())
            {
                return std::wstring(
                    configured.data(),
                    static_cast<std::size_t>(configuredLength));
            }
            std::vector<wchar_t> buffer(32768, L'\0');
            const DWORD length = GetModuleFileNameW(
                nullptr, buffer.data(), static_cast<DWORD>(buffer.size()));
            if (length == 0 || static_cast<std::size_t>(length) >= buffer.size())
            {
                return L"";
            }
            const std::wstring module(
                buffer.data(), static_cast<std::size_t>(length));
            const std::size_t separator = module.find_last_of(L"\\/");
            return separator == std::wstring::npos
                ? L""
                : module.substr(0, separator);
        }

        void JoinNoThrow(std::thread& worker) noexcept
        {
            if (!worker.joinable()) return;
            try
            {
                worker.join();
            }
            catch (...)
            {
                // Stop() is called from the destructor. A failed join must
                // not escape noexcept or leave a joinable std::thread whose
                // destructor would terminate the coordinator.
                try
                {
                    worker.detach();
                }
                catch (...)
                {
                }
            }
        }
    }

    struct BackendClient::Implementation
    {
        HWND window{};
        HANDLE process{};
        HANDLE threadHandle{};
        HANDLE job{};
        HANDLE inputWrite{};
        HANDLE outputRead{};
        HANDLE errorRead{};
        std::thread reader;
        std::thread errorReader;
        std::thread writer;
        std::atomic<bool> running{};
        std::atomic<bool> expectedClose{};
        std::mutex writeMutex;
        std::condition_variable writeReady;
        std::deque<std::string> writes;
        bool writeStopping{};
        std::mutex dataMutex;
        std::condition_variable errorReaderFinished;
        bool errorReaderDone{};
        BackendSnapshot snapshot;
        bool snapshotPending{};
        std::unordered_map<std::wstring, int> motionTargets;
        bool motionPending{};
        BackendOptimizationPlan plan;
        BackendOptimizationPlan buildingPlan;
        bool buildingPlanActive{};
        std::size_t buildingPlanExpectedRows{};
        std::unordered_set<std::wstring> buildingPlanUids;
        bool planPending{};
        BackendHopPlan hopPlan;
        BackendHopPlan buildingHopPlan;
        bool buildingHopPlanActive{};
        std::size_t buildingHopPlanExpectedRows{};
        std::unordered_set<std::wstring> buildingHopPlanUids;
        bool hopPlanPending{};
        bool protocolFailurePublished{};
        std::vector<BackendDongle> buildingRows;
        std::uint64_t buildingGeneration{};
        std::size_t buildingExpectedRows{};
        bool buildingSnapshotComplete{ true };
        bool buildingSnapshotActive{};
        std::unordered_set<std::wstring> buildingRowUids;
        std::deque<BackendEvent> events;
        std::wstring stderrTail;

        void ResetBuildingPlan()
        {
            buildingPlan = {};
            buildingPlanActive = false;
            buildingPlanExpectedRows = 0;
            buildingPlanUids.clear();
        }

        void ResetBuildingHopPlan()
        {
            buildingHopPlan = {};
            buildingHopPlanActive = false;
            buildingHopPlanExpectedRows = 0;
            buildingHopPlanUids.clear();
        }

        void ResetBuildingSnapshot()
        {
            buildingRows.clear();
            buildingExpectedRows = 0;
            buildingSnapshotComplete = true;
            buildingSnapshotActive = false;
            buildingRowUids.clear();
        }

        void PublishEvent(BackendEvent event)
        {
            {
                std::lock_guard<std::mutex> guard(dataMutex);
                // Only command lifecycle and process-health events travel
                // through this queue. Device state is carried exclusively by
                // versioned snapshots, so no lossy LINK/TRACKER side channel
                // needs special eviction rules.
                events.push_back(std::move(event));
            }
            if (IsWindow(window)) PostMessageW(window, BackendEventMessage, 0, 0);
        }

        static bool ParseChannels(
            const std::wstring& channels,
            const std::wstring& rssi,
            std::array<BackendChannel, 7>& result)
        {
            const std::vector<std::string> channelFields = Split(WideToUtf8(channels), ',');
            const std::vector<std::string> rssiFields = Split(WideToUtf8(rssi), ',');
            if (channelFields.size() != result.size()
                || rssiFields.size() != result.size())
            {
                return false;
            }
            for (std::size_t index = 0; index < result.size(); ++index)
            {
                long long parsed{};
                if (!ParseInteger(Utf8ToWide(channelFields[index]), parsed)
                    || !FitsInt(parsed))
                {
                    return false;
                }
                result[index].frequency = static_cast<int>(parsed);
                if (!rssiFields[index].empty())
                {
                    if (!ParseInteger(Utf8ToWide(rssiFields[index]), parsed)
                        || !FitsInt(parsed))
                    {
                        return false;
                    }
                    result[index].rssi = static_cast<int>(parsed);
                    result[index].hasRssi = true;
                }
            }
            return true;
        }

        static bool ParseChannelNumbers(
            const std::wstring& channels,
            std::array<int, 7>& result)
        {
            const std::vector<std::string> fields = Split(
                WideToUtf8(channels), ',');
            if (fields.size() != result.size()) return false;
            for (std::size_t index = 0; index < result.size(); ++index)
            {
                long long parsed{};
                if (!ParseInteger(Utf8ToWide(fields[index]), parsed)
                    || !FitsInt(parsed))
                {
                    return false;
                }
                result[index] = static_cast<int>(parsed);
            }
            return true;
        }


        static bool ParseOptionalBoolean(
            const std::wstring& field,
            bool& value,
            bool& present)
        {
            present = !field.empty();
            if (!present) return true;
            if (field != L"0" && field != L"1") return false;
            value = field == L"1";
            return true;
        }

        static bool ParseOptionalAnchor(
            const std::wstring& field,
            int& value,
            bool& present)
        {
            present = false;
            if (field.empty()) return true;
            long long parsed{};
            if (!ParseInteger(field, parsed) || parsed < 0 || parsed > 6) return false;
            value = static_cast<int>(parsed);
            present = true;
            return true;
        }

        static bool ParseHopCost(
            const std::wstring& field,
            std::array<int, 6>& result)
        {
            const std::vector<std::string> fields = Split(WideToUtf8(field), ',');
            if (fields.size() != result.size()) return false;
            for (std::size_t index = 0; index < result.size(); ++index)
            {
                long long parsed{};
                if (!ParseInteger(Utf8ToWide(fields[index]), parsed)
                    || parsed < 0
                    || !FitsInt(parsed))
                {
                    return false;
                }
                result[index] = static_cast<int>(parsed);
            }
            return true;
        }

        static bool ValidHopSupport(const std::wstring& value)
        {
            return value == L"SUPPORTED"
                || value == L"UNSUPPORTED"
                || value == L"UNKNOWN"
                || value == L"NOT_APPLICABLE";
        }

        static bool ValidHopState(const std::wstring& value)
        {
            return value == L"NOT_APPLICABLE"
                || value == L"UNSUPPORTED"
                || value == L"UNKNOWN"
                || value == L"NO_SYNC"
                || value == L"INVALID_TABLE"
                || value == L"MEASURING"
                || value == L"SINGLE"
                || value == L"TOO_MANY"
                || value == L"STALE"
                || value == L"MISMATCH"
                || value == L"APPLIED";
        }

        static bool ValidSyncRuntimeState(const std::wstring& value)
        {
            return value == L"UNKNOWN"
                || value == L"OFF"
                || value == L"MEASURING"
                || value == L"ACQUIRING"
                || value == L"LOCKED"
                || value == L"FAULT"
                || value == L"NOT_APPLICABLE";
        }

        static bool ValidRole(const std::wstring& value)
        {
            return value == L"CAT"
                || value == L"STOCK";
        }

        static bool ValidTrackerLink(const std::wstring& value)
        {
            return value == L"UNKNOWN"
                || value == L"DISCONNECTED"
                || value == L"CONNECTED"
                || value == L"NOT_APPLICABLE";
        }

        static bool ValidTrackerIdentity(const std::wstring& value)
        {
            return value == L"UNKNOWN"
                || value == L"NONE"
                || value == L"PENDING"
                || value == L"KNOWN"
                || value == L"FAILED"
                || value == L"NOT_APPLICABLE";
        }

        void ParseLine(const std::string& line)
        {
            const std::vector<std::string> encoded = Split(line, '\t');
            std::vector<std::wstring> fields;
            fields.reserve(encoded.size());
            for (const std::string& field : encoded) fields.push_back(DecodeField(field));
            if (fields.empty()) return;

            if (fields[0] == L"READY")
            {
                BackendEvent event;
                event.kind = L"READY";
                long long protocol{};
                long long abi{};
                if (fields.size() != 5
                    || fields[4].empty()
                    || !ParseInteger(fields[1], protocol)
                    || !ParseInteger(fields[3], abi)
                    || protocol < 0
                    || !FitsInt(protocol)
                    || abi < 0
                    || abi > UINT32_MAX)
                {
                    event.kind = L"FATAL";
                    event.operation = L"PROTOCOL";
                    event.errorCode = L"INVALID_READY";
                    event.message = L"Invalid backend handshake";
                    event.error = true;
                    PublishEvent(std::move(event));
                    return;
                }
                event.protocolVersion = static_cast<int>(protocol);
                event.backendBuild = fields[2];
                event.firmwareAbi = static_cast<std::uint32_t>(abi);
                event.sessionId = fields[4];
                PublishEvent(std::move(event));
                return;
            }

            if (fields[0] == L"PLAN")
            {
                ResetBuildingPlan();
                std::array<long long, 5> numbers{};
                bool valid = fields.size() == 8
                    && !fields[1].empty()
                    && (fields[2] == L"0" || fields[2] == L"1");
                for (std::size_t index = 0; valid && index < numbers.size(); ++index)
                {
                    valid = ParseInteger(fields[index + 3], numbers[index])
                        && numbers[index] >= 0
                        && FitsInt(numbers[index]);
                }
                if (!valid
                    || numbers[4] > static_cast<long long>(MaximumPlanRows))
                {
                    ResetBuildingPlan();
                    PublishEvent({
                        L"ERROR", L"PLAN", L"", L"PLAN_HEADER_INVALID",
                        L"optimization plan header is invalid",
                        0, L"", 0, L"", true
                    });
                    return;
                }
                buildingPlanActive = true;
                buildingPlan.token = fields[1];
                buildingPlan.includeFixed = fields[2] == L"1";
                buildingPlan.fixedCount = static_cast<int>(numbers[0]);
                buildingPlan.baselineExactPairs = static_cast<int>(numbers[1]);
                buildingPlan.optimizedExactPairs = static_cast<int>(numbers[2]);
                buildingPlan.changedCount = static_cast<int>(numbers[3]);
                buildingPlanExpectedRows = static_cast<std::size_t>(numbers[4]);
                return;
            }
            if (fields[0] == L"PLAN_ROW")
            {
                BackendPlanAssignment assignment;
                long long phase{};
                if (fields.size() != 8
                    || !buildingPlanActive
                    || fields[1] != buildingPlan.token
                    || fields[2].empty()
                    || fields[4].empty()
                    || !ParseChannelNumbers(fields[5], assignment.channels)
                    || !ParseInteger(fields[6], phase)
                    || !FitsInt(phase)
                    || (phase != 0 && phase != 750)
                    || (fields[7] != L"0" && fields[7] != L"1")
                    || buildingPlan.assignments.size() >= buildingPlanExpectedRows
                    || !buildingPlanUids.insert(fields[2]).second)
                {
                    PublishEvent({
                        L"ERROR", L"PLAN", L"", L"PLAN_ROW_INVALID",
                        L"optimization plan row is outside its frame or duplicated",
                        0, L"", 0, L"", true
                    });
                    ResetBuildingPlan();
                    return;
                }
                assignment.uid = fields[2];
                assignment.serial = fields[3];
                assignment.plannedWatchmanId = fields[4];
                assignment.syncPhaseUs = static_cast<int>(phase);
                assignment.changesIdentity = fields[7] == L"1";
                buildingPlan.assignments.push_back(std::move(assignment));
                return;
            }
            if (fields[0] == L"PLAN_END")
            {
                if (fields.size() != 2
                    || !buildingPlanActive
                    || fields[1] != buildingPlan.token
                    || buildingPlan.assignments.size() != buildingPlanExpectedRows)
                {
                    PublishEvent({
                        L"ERROR", L"PLAN", L"", L"PLAN_END_MISMATCH",
                        L"optimization plan end mismatch",
                        0, L"", 0, L"", true
                    });
                    ResetBuildingPlan();
                    return;
                }
                {
                    std::lock_guard<std::mutex> guard(dataMutex);
                    plan = std::move(buildingPlan);
                    planPending = true;
                }
                ResetBuildingPlan();
                if (IsWindow(window)) PostMessageW(window, BackendPlanMessage, 0, 0);
                return;
            }

            if (fields[0] == L"HOP_PLAN")
            {
                ResetBuildingHopPlan();
                long long rows{};
                long long writeRows{};
                BackendHopPlan header;
                if (fields.size() != 7
                    || fields[1].empty()
                    || (fields[2] != L"APPLY" && fields[2] != L"CLEAR")
                    || !ParseInteger(fields[3], rows)
                    || !ParseInteger(fields[4], writeRows)
                    || rows < 0
                    || rows > static_cast<long long>(MaximumPlanRows)
                    || writeRows < 0
                    || writeRows > rows
                    || !ParseHopCost(fields[5], header.baselineCost)
                    || !ParseHopCost(fields[6], header.plannedCost))
                {
                    PublishEvent({
                        L"ERROR", L"HOP_PLAN", L"", L"HOP_PLAN_HEADER_INVALID",
                        L"hop plan header is invalid",
                        0, L"", 0, L"", true
                    });
                    return;
                }
                header.token = fields[1];
                header.clear = fields[2] == L"CLEAR";
                header.writeCount = static_cast<int>(writeRows);
                buildingHopPlan = std::move(header);
                buildingHopPlanActive = true;
                buildingHopPlanExpectedRows = static_cast<std::size_t>(rows);
                return;
            }
            if (fields[0] == L"HOP_PLAN_ROW")
            {
                BackendHopPlanRow row;
                bool valid = fields.size() == 11
                    && buildingHopPlanActive
                    && fields[1] == buildingHopPlan.token
                    && !fields[2].empty()
                    && (fields[9] == L"WRITE"
                        || fields[9] == L"KEEP"
                        || fields[9] == L"SKIP")
                    && ValidHopState(fields[10])
                    && ParseOptionalAnchor(
                        fields[6], row.measuredAnchor, row.hasMeasuredAnchor)
                    && ParseOptionalAnchor(
                        fields[7], row.storedAnchor, row.hasStoredAnchor)
                    && ParseOptionalAnchor(
                        fields[8], row.plannedAnchor, row.hasPlannedAnchor)
                    && buildingHopPlan.rows.size() < buildingHopPlanExpectedRows;
                if (valid && !fields[5].empty())
                {
                    long long phase{};
                    valid = ParseInteger(fields[5], phase)
                        && (phase == 0 || phase == 750);
                    if (valid)
                    {
                        row.phaseUs = static_cast<int>(phase);
                        row.hasPhase = true;
                    }
                }
                // A write without a target is only meaningful when clearing.
                valid = valid
                    && (fields[9] != L"WRITE"
                        || buildingHopPlan.clear
                        || row.hasPlannedAnchor)
                    && buildingHopPlanUids.insert(fields[2]).second;
                if (!valid)
                {
                    PublishEvent({
                        L"ERROR", L"HOP_PLAN", L"", L"HOP_PLAN_ROW_INVALID",
                        L"hop plan row is outside its frame, duplicated or malformed",
                        0, L"", 0, L"", true
                    });
                    ResetBuildingHopPlan();
                    return;
                }
                row.uid = fields[2];
                row.serial = fields[3];
                row.usbDomain = fields[4];
                row.action = fields[9];
                row.state = fields[10];
                buildingHopPlan.rows.push_back(std::move(row));
                return;
            }
            if (fields[0] == L"HOP_PLAN_END")
            {
                std::size_t writeRows{};
                for (const BackendHopPlanRow& row : buildingHopPlan.rows)
                {
                    if (row.action == L"WRITE") ++writeRows;
                }
                if (fields.size() != 2
                    || !buildingHopPlanActive
                    || fields[1] != buildingHopPlan.token
                    || buildingHopPlan.rows.size() != buildingHopPlanExpectedRows
                    || writeRows != static_cast<std::size_t>(buildingHopPlan.writeCount))
                {
                    PublishEvent({
                        L"ERROR", L"HOP_PLAN", L"", L"HOP_PLAN_END_MISMATCH",
                        L"hop plan end mismatch",
                        0, L"", 0, L"", true
                    });
                    ResetBuildingHopPlan();
                    return;
                }
                {
                    std::lock_guard<std::mutex> guard(dataMutex);
                    hopPlan = std::move(buildingHopPlan);
                    hopPlanPending = true;
                }
                ResetBuildingHopPlan();
                if (IsWindow(window)) PostMessageW(window, BackendHopPlanMessage, 0, 0);
                return;
            }

            if (fields[0] == L"SNAPSHOT")
            {
                long long generation{};
                long long expectedRows{};
                if (fields.size() != 4
                    || !ParseInteger(fields[1], generation)
                    || !ParseInteger(fields[2], expectedRows)
                    || generation < 0
                    || expectedRows < 0
                    || expectedRows > static_cast<long long>(MaximumSnapshotRows)
                    || (fields[3] != L"COMPLETE" && fields[3] != L"STARTUP"))
                {
                    ResetBuildingSnapshot();
                    PublishEvent({
                        L"ERROR", L"SNAPSHOT", L"", L"SNAPSHOT_HEADER_INVALID",
                        L"snapshot header is invalid",
                        0, L"", 0, L"", true
                    });
                    return;
                }
                buildingGeneration = static_cast<std::uint64_t>(std::max<long long>(0, generation));
                buildingExpectedRows = static_cast<std::size_t>(expectedRows);
                buildingSnapshotComplete = fields[3] == L"COMPLETE";
                buildingRows.clear();
                buildingRowUids.clear();
                buildingSnapshotActive = true;
                return;
            }
            if (fields[0] == L"ROW")
            {
                BackendDongle row;
                if (fields.size() != 26
                    || !buildingSnapshotActive
                    || fields[1].empty()
                    || (fields[12] != L"0" && fields[12] != L"1")
                    || !ValidRole(fields[3])
                    || !ValidSyncRuntimeState(fields[8])
                    || !ValidTrackerLink(fields[13])
                    || !ValidTrackerIdentity(fields[14])
                    || (fields[17] != L"" && fields[17] != L"SEARCHING")
                    || !ValidHopSupport(fields[19])
                    || !ValidHopState(fields[24])
                    || !ParseChannels(fields[5], fields[6], row.channels)
                    || buildingRows.size() >= buildingExpectedRows
                    || !buildingRowUids.insert(fields[1]).second)
                {
                    ResetBuildingSnapshot();
                    PublishEvent({
                        L"ERROR", L"SNAPSHOT", L"", L"SNAPSHOT_ROW_INVALID",
                        L"snapshot row is outside its frame or duplicated",
                        0, L"", 0, L"", true
                    });
                    return;
                }
                row.uid = fields[1];
                row.serial = fields[2];
                row.role = fields[3];
                row.board = fields[4];
                bool validRow = ParseOptionalBoolean(
                    fields[7],
                    row.syncConfigured,
                    row.hasSyncConfigured);
                row.syncRuntimeState = fields[8];
                long long number{};
                if (!fields[9].empty())
                {
                    validRow = validRow && ParseInteger(fields[9], number)
                        && FitsInt(number)
                        && (number == 0 || number == 750);
                    if (validRow)
                    {
                        row.syncPhaseUs = static_cast<int>(number);
                        row.hasSyncPhase = true;
                    }
                }
                row.usbDomain = fields[10];
                row.error = fields[11];
                row.readOnly = fields[12] == L"1";
                row.trackerLink = fields[13];
                row.trackerIdentity = fields[14];
                row.trackerSerial = fields[15];
                row.trackerIdentityError = fields[16];
                row.pairingState = fields[17];
                if (!fields[18].empty())
                {
                    const bool validRemaining = ParseInteger(fields[18], number)
                        && number >= 0
                        && number <= 3600;
                    validRow = validRow && validRemaining;
                    if (validRemaining)
                    {
                        row.pairingRemainingSeconds = static_cast<int>(number);
                        row.hasPairingRemainingSeconds = true;
                    }
                }
                row.hopSupport = fields[19];
                row.firmwareVersion = fields[20];
                row.hopState = fields[24];
                validRow = validRow
                    && ParseOptionalAnchor(
                        fields[21], row.hopAnchor, row.hasHopAnchor)
                    && ParseOptionalAnchor(
                        fields[22], row.hopPlanAnchor, row.hasHopPlanAnchor)
                    && ParseOptionalAnchor(
                        fields[25], row.hopRecommended, row.hasHopRecommended);
                if (!fields[23].empty())
                {
                    const bool validCorrections = ParseInteger(fields[23], number)
                        && number >= 0
                        && number <= 15;
                    validRow = validRow && validCorrections;
                    if (validCorrections)
                    {
                        row.hopCorrections = static_cast<int>(number);
                        row.hasHopCorrections = true;
                    }
                }
                // Only a CAT carries a hop plan, and a plan state other than
                // "not applicable" is meaningless on anything else.
                validRow = validRow
                    && ((row.role == L"CAT")
                        == (row.hopSupport != L"NOT_APPLICABLE"))
                    && ((row.hopSupport == L"NOT_APPLICABLE")
                        == (row.hopState == L"NOT_APPLICABLE"));
                const bool managed = !row.readOnly
                    && row.role == L"CAT";
                const bool trackerCoherent =
                    (row.trackerLink == L"CONNECTED"
                        && (row.trackerIdentity == L"PENDING"
                            || row.trackerIdentity == L"KNOWN"
                            || row.trackerIdentity == L"FAILED"))
                    || (row.trackerLink == L"DISCONNECTED"
                        && row.trackerIdentity == L"NONE")
                    || (row.trackerLink == L"UNKNOWN"
                        && row.trackerIdentity == L"UNKNOWN")
                    || (row.trackerLink == L"NOT_APPLICABLE"
                        && row.trackerIdentity == L"NOT_APPLICABLE");
                validRow = validRow
                    && (!managed
                        || (row.hasSyncConfigured
                            && row.syncRuntimeState != L"UNKNOWN"
                            && row.syncRuntimeState != L"NOT_APPLICABLE"))
                    && trackerCoherent
                    && (row.trackerIdentity != L"KNOWN"
                        || !row.trackerSerial.empty())
                    && (row.trackerIdentity == L"KNOWN"
                        || row.trackerSerial.empty());
                if (!validRow)
                {
                    ResetBuildingSnapshot();
                    PublishEvent({
                        L"ERROR", L"SNAPSHOT", L"", L"SNAPSHOT_ROW_INVALID",
                        L"snapshot row contains malformed values",
                        0, L"", 0, L"", true
                    });
                    return;
                }
                buildingRows.push_back(std::move(row));
                return;
            }
            if (fields[0] == L"END")
            {
                long long generation{};
                if (fields.size() != 2
                    || !ParseInteger(fields[1], generation)
                    || !buildingSnapshotActive
                    || generation < 0
                    || static_cast<std::uint64_t>(std::max<long long>(0, generation)) != buildingGeneration
                    || buildingRows.size() != buildingExpectedRows)
                {
                    PublishEvent({
                        L"ERROR", L"SNAPSHOT", L"", L"SNAPSHOT_MISMATCH",
                        L"snapshot generation mismatch",
                        0, L"", 0, L"", true
                    });
                    ResetBuildingSnapshot();
                    return;
                }
                {
                    std::lock_guard<std::mutex> guard(dataMutex);
                    snapshot.generation = buildingGeneration;
                    snapshot.complete = buildingSnapshotComplete;
                    snapshot.dongles = std::move(buildingRows);
                    snapshotPending = true;
                }
                ResetBuildingSnapshot();
                if (IsWindow(window)) PostMessageW(window, BackendSnapshotMessage, 0, 0);
                return;
            }

            if (fields[0] == L"MOTION")
            {
                long long target{};
                if (fields.size() != 3
                    || fields[1].empty()
                    || !ParseInteger(fields[2], target)
                    || target < 0
                    || target > 1000)
                {
                    PublishEvent({
                        L"ERROR", L"MOTION", L"", L"INVALID_MOTION",
                        L"invalid motion target",
                        0, L"", 0, L"", true
                    });
                    return;
                }
                bool notify{};
                {
                    std::lock_guard<std::mutex> guard(dataMutex);
                    notify = !motionPending;
                    motionTargets[fields[1]] = static_cast<int>(target);
                    motionPending = true;
                }
                if (notify && IsWindow(window))
                {
                    PostMessageW(window, BackendMotionMessage, 0, 0);
                }
                return;
            }

            const bool terminalRecord = fields[0] == L"BEGIN"
                || fields[0] == L"PROGRESS"
                || fields[0] == L"RESULT"
                || fields[0] == L"OK"
                || fields[0] == L"ERROR"
                || fields[0] == L"FATAL"
                || fields[0] == L"CLOSED";
            if (!terminalRecord)
            {
                if (!protocolFailurePublished)
                {
                    protocolFailurePublished = true;
                    PublishEvent({
                        L"FATAL", L"PROTOCOL", L"", L"UNKNOWN_RECORD",
                        L"The backend sent a record of unknown type", 0,
                        L"", 0, L"", true
                    });
                }
                return;
            }

            BackendEvent event;
            event.kind = fields[0];
            event.operation = fields.size() > 1 ? fields[1] : L"";
            event.requestId = fields.size() > 2 ? fields[2] : L"";
            if (fields[0] == L"ERROR" || fields[0] == L"FATAL")
            {
                event.error = true;
                event.errorCode = fields.size() > 3 ? fields[3] : L"UNKNOWN";
                if (fields.size() > 5)
                {
                    event.message = fields[4].empty()
                        ? fields[5]
                        : fields[4] + L": " + fields[5];
                }
                else if (fields.size() > 4)
                {
                    event.message = fields[4];
                }
                else if (fields.size() > 3)
                {
                    event.message = fields[3];
                }
            }
            else if (fields.size() > 3)
            {
                event.message = fields[3];
            }
            long long stageIndex{};
            long long stageTotal{};
            long long stageDone{};
            long long stageGoal{};
            if (event.kind == L"PROGRESS" && fields.size() == 10
                && ParseInteger(fields[5], stageIndex)
                && ParseInteger(fields[6], stageTotal)
                && ParseInteger(fields[8], stageDone)
                && ParseInteger(fields[9], stageGoal)
                && stageIndex >= 0 && stageTotal >= stageIndex && stageTotal <= 64
                && stageDone >= -1 && stageGoal >= stageDone && stageGoal <= 1000)
            {
                event.stage = fields[4];
                event.stageIndex = static_cast<int>(stageIndex);
                event.stageTotal = static_cast<int>(stageTotal);
                event.stageUid = fields[7];
                event.stageDone = static_cast<int>(stageDone);
                event.stageGoal = static_cast<int>(stageGoal);
            }
            PublishEvent(std::move(event));
        }

        void ReaderMain(HANDLE pipe)
        {
            std::string pending;
            std::array<char, 4096> buffer{};
            while (running.load())
            {
                DWORD read{};
                if (!ReadFile(pipe, buffer.data(), static_cast<DWORD>(buffer.size()), &read, nullptr)
                    || read == 0)
                {
                    break;
                }
                pending.append(buffer.data(), read);
                if (pending.size() > MaximumProtocolLineBytes
                    && pending.find('\n') == std::string::npos)
                {
                    PublishEvent({
                        L"FATAL", L"PROTOCOL", L"", L"LINE_TOO_LONG",
                        L"backend protocol line exceeds the size limit",
                        0, L"", 0, L"", true
                    });
                    break;
                }
                for (;;)
                {
                    const std::size_t newline = pending.find('\n');
                    if (newline == std::string::npos) break;
                    std::string line = pending.substr(0, newline);
                    pending.erase(0, newline + 1);
                    if (line.size() > MaximumProtocolLineBytes)
                    {
                        PublishEvent({
                            L"FATAL", L"PROTOCOL", L"", L"LINE_TOO_LONG",
                            L"backend protocol line exceeds the size limit",
                            0, L"", 0, L"", true
                        });
                        running.store(false);
                        return;
                    }
                    if (!line.empty() && line.back() == '\r') line.pop_back();
                    if (!line.empty()) ParseLine(line);
                }
            }
            running.store(false);
            writeReady.notify_all();
            if (!expectedClose.load())
            {
                std::wstring message = L"backend process closed";
                {
                    std::unique_lock<std::mutex> guard(dataMutex);
                    errorReaderFinished.wait_for(
                        guard,
                        std::chrono::milliseconds(250),
                        [this]() { return errorReaderDone; });
                    if (!stderrTail.empty())
                    {
                        message += L": " + stderrTail;
                    }
                }
                PublishEvent({
                    L"CLOSED", L"BACKEND", L"", L"UNEXPECTED_EOF",
                    std::move(message), 0, L"", 0, L"", true
                });
            }
        }

        void ErrorReaderMain(HANDLE pipe)
        {
            std::string pending;
            std::array<char, 2048> buffer{};
            for (;;)
            {
                DWORD read{};
                if (!ReadFile(
                        pipe, buffer.data(), static_cast<DWORD>(buffer.size()),
                        &read, nullptr)
                    || read == 0)
                {
                    break;
                }
                pending.append(buffer.data(), read);
                if (pending.size() > MaximumProtocolLineBytes)
                {
                    pending.resize(MaximumProtocolLineBytes);
                }
                for (;;)
                {
                    const std::size_t newline = pending.find('\n');
                    if (newline == std::string::npos) break;
                    std::string line = pending.substr(0, newline);
                    pending.erase(0, newline + 1);
                    if (!line.empty() && line.back() == '\r') line.pop_back();
                    if (!line.empty())
                    {
                        const std::wstring decoded = Utf8ToWide(line);
                        if (!decoded.empty())
                        {
                            std::lock_guard<std::mutex> guard(dataMutex);
                            if (!stderrTail.empty()) stderrTail += L" | ";
                            stderrTail += decoded;
                            if (stderrTail.size() > MaximumStderrTailCharacters)
                            {
                                stderrTail.erase(
                                    0,
                                    stderrTail.size()
                                        - MaximumStderrTailCharacters);
                            }
                        }
                    }
                }
            }
            {
                std::lock_guard<std::mutex> guard(dataMutex);
                errorReaderDone = true;
            }
            errorReaderFinished.notify_all();
        }

        void WriterMain(HANDLE pipe)
        {
            for (;;)
            {
                std::string line;
                {
                    std::unique_lock<std::mutex> guard(writeMutex);
                    writeReady.wait(guard, [this]()
                    {
                        return writeStopping
                            || !running.load()
                            || !writes.empty();
                    });
                    if (!running.load()) return;
                    if (writes.empty())
                    {
                        if (writeStopping) return;
                        continue;
                    }
                    line = std::move(writes.front());
                    writes.pop_front();
                }
                DWORD written{};
                if (!WriteFile(
                        pipe, line.data(), static_cast<DWORD>(line.size()),
                        &written, nullptr)
                    || written != line.size())
                {
                    const DWORD failure = GetLastError();
                    running.store(false);
                    if (!expectedClose.load())
                    {
                        PublishEvent({
                            L"ERROR", L"BACKEND", L"", L"WRITE_FAILED",
                            L"Could not send the command to the backend (Win32 "
                                + std::to_wstring(failure) + L")",
                            0, L"", 0, L"", true
                        });
                    }
                    return;
                }
            }
        }
    };

    BackendClient::BackendClient()
        : implementation_(std::make_unique<Implementation>())
    {
    }

    BackendClient::~BackendClient()
    {
        Stop();
    }

    bool BackendClient::Start(
        HWND notificationWindow,
        const std::wstring& workspace,
        bool allowDevelopmentFallback,
        bool diagnosticsEnabled)
    {
#if defined(KOTLETKA_RELEASE_BUILD)
        // Keep one ABI for test and release builds, but make the production
        // object independent of the source-tree fallback and its command
        // strings. A packaged release may execute only its sibling runtime.
        (void)workspace;
        (void)allowDevelopmentFallback;
#endif
        Stop();
        implementation_->window = notificationWindow;
        implementation_->expectedClose.store(false);
        {
            std::lock_guard<std::mutex> writeGuard(implementation_->writeMutex);
            implementation_->writes.clear();
            implementation_->writeStopping = false;
        }
        {
            std::lock_guard<std::mutex> dataGuard(implementation_->dataMutex);
            implementation_->snapshot = {};
            implementation_->snapshotPending = false;
            implementation_->motionTargets.clear();
            implementation_->motionPending = false;
            implementation_->plan = {};
            implementation_->ResetBuildingPlan();
            implementation_->planPending = false;
            implementation_->hopPlan = {};
            implementation_->ResetBuildingHopPlan();
            implementation_->hopPlanPending = false;
            implementation_->protocolFailurePublished = false;
            implementation_->ResetBuildingSnapshot();
            implementation_->events.clear();
            implementation_->stderrTail.clear();
            implementation_->errorReaderDone = false;
        }

        SECURITY_ATTRIBUTES security{ sizeof(security), nullptr, TRUE };
        HANDLE childInputRead{};
        HANDLE childOutputWrite{};
        HANDLE childErrorWrite{};
        if (!CreatePipe(&childInputRead, &implementation_->inputWrite, &security, 0)
            || !SetHandleInformation(implementation_->inputWrite, HANDLE_FLAG_INHERIT, 0)
            || !CreatePipe(&implementation_->outputRead, &childOutputWrite, &security, 0)
            || !SetHandleInformation(implementation_->outputRead, HANDLE_FLAG_INHERIT, 0)
            || !CreatePipe(&implementation_->errorRead, &childErrorWrite, &security, 0)
            || !SetHandleInformation(implementation_->errorRead, HANDLE_FLAG_INHERIT, 0))
        {
            if (childInputRead) CloseHandle(childInputRead);
            if (childOutputWrite) CloseHandle(childOutputWrite);
            if (childErrorWrite) CloseHandle(childErrorWrite);
            Stop();
            return false;
        }

        const std::wstring moduleDirectory = ModuleDirectory();
        const std::wstring siblingBackendDirectory = moduleDirectory.empty()
            ? L""
            : moduleDirectory + L"\\backend";
        const std::wstring siblingBackend = siblingBackendDirectory.empty()
            ? L""
            : siblingBackendDirectory + L"\\KotletkaCoordinatorBackend.exe";
        const DWORD siblingAttributes = siblingBackend.empty()
            ? INVALID_FILE_ATTRIBUTES
            : GetFileAttributesW(siblingBackend.c_str());
        std::wstring commandLine;
        std::wstring applicationPath;
        std::wstring workingDirectory;
        if (siblingAttributes != INVALID_FILE_ATTRIBUTES
            && (siblingAttributes & FILE_ATTRIBUTE_DIRECTORY) == 0)
        {
            applicationPath = siblingBackend;
            commandLine = QuoteCommandArgument(siblingBackend)
                + L" --kotletka-coordinator-child";
            // A packaged release must remain self-contained when its folder
            // is copied anywhere; it must not depend on the source-tree
            // layout that happened to produce it.
            workingDirectory = siblingBackendDirectory;
        }
#if !defined(KOTLETKA_RELEASE_BUILD)
        else if (allowDevelopmentFallback)
        {
            workingDirectory = workspace;
            const std::wstring developmentBackendDirectory = workspace
                + L"\\build\\CoordinatorNativeBackend\\KotletkaCoordinatorBackend";
            const std::wstring developmentBackend = developmentBackendDirectory
                + L"\\KotletkaCoordinatorBackend.exe";
            const DWORD developmentAttributes = GetFileAttributesW(
                developmentBackend.c_str());
            if (developmentAttributes != INVALID_FILE_ATTRIBUTES
                && (developmentAttributes & FILE_ATTRIBUTE_DIRECTORY) == 0)
            {
                applicationPath = developmentBackend;
                commandLine = QuoteCommandArgument(developmentBackend)
                    + L" --kotletka-coordinator-child";
                workingDirectory = developmentBackendDirectory;
            }
            else
            {
                const std::wstring script = workspace
                    + L"\\tools\\watchman_coordinator2_native_bridge.py";
                commandLine = L"python.exe -u " + QuoteCommandArgument(script)
                    + L" --kotletka-coordinator-child";
            }
        }
#endif
        else
        {
            CloseHandle(childInputRead);
            CloseHandle(childOutputWrite);
            CloseHandle(childErrorWrite);
            Stop();
            SetLastError(ERROR_FILE_NOT_FOUND);
            return false;
        }
        if (diagnosticsEnabled)
        {
            commandLine += L" --diagnostics";
        }
        std::vector<wchar_t> mutableCommand(commandLine.begin(), commandLine.end());
        mutableCommand.push_back(L'\0');

        STARTUPINFOEXW startup{};
        startup.StartupInfo.cb = sizeof(startup);
        // This is a deliberately windowless helper. Without FORCEOFFFEEDBACK,
        // Windows can treat its long-lived startup as a second GUI launch and
        // keep the application-starting cursor spinning even after the real
        // coordinator window is already visible.
        startup.StartupInfo.dwFlags = STARTF_USESTDHANDLES
            | STARTF_USESHOWWINDOW
            | STARTF_FORCEOFFFEEDBACK;
        startup.StartupInfo.wShowWindow = SW_HIDE;
        startup.StartupInfo.hStdInput = childInputRead;
        startup.StartupInfo.hStdOutput = childOutputWrite;
        startup.StartupInfo.hStdError = childErrorWrite;

        SIZE_T attributeBytes{};
        InitializeProcThreadAttributeList(nullptr, 1, 0, &attributeBytes);
        std::vector<unsigned char> attributeStorage(attributeBytes);
        startup.lpAttributeList = reinterpret_cast<PPROC_THREAD_ATTRIBUTE_LIST>(
            attributeStorage.data());
        HANDLE inheritedHandles[] = {
            childInputRead, childOutputWrite, childErrorWrite
        };
        const bool attributeListInitialized = attributeBytes != 0
            && InitializeProcThreadAttributeList(
                startup.lpAttributeList, 1, 0, &attributeBytes) != FALSE;
        if (!attributeListInitialized
            || !UpdateProcThreadAttribute(
                startup.lpAttributeList,
                0,
                PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                inheritedHandles,
                sizeof(inheritedHandles),
                nullptr,
                nullptr))
        {
            if (attributeListInitialized)
            {
                DeleteProcThreadAttributeList(startup.lpAttributeList);
            }
            CloseHandle(childInputRead);
            CloseHandle(childOutputWrite);
            CloseHandle(childErrorWrite);
            Stop();
            return false;
        }

        HANDLE job = CreateJobObjectW(nullptr, nullptr);
        JOBOBJECT_EXTENDED_LIMIT_INFORMATION jobLimits{};
        jobLimits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        if (!job || !SetInformationJobObject(
                job,
                JobObjectExtendedLimitInformation,
                &jobLimits,
                sizeof(jobLimits)))
        {
            DeleteProcThreadAttributeList(startup.lpAttributeList);
            if (job) CloseHandle(job);
            CloseHandle(childInputRead);
            CloseHandle(childOutputWrite);
            CloseHandle(childErrorWrite);
            Stop();
            return false;
        }

        PROCESS_INFORMATION process{};
        const BOOL created = CreateProcessW(
            applicationPath.empty() ? nullptr : applicationPath.c_str(),
            mutableCommand.data(),
            nullptr,
            nullptr,
            TRUE,
            CREATE_NO_WINDOW | CREATE_UNICODE_ENVIRONMENT
                | CREATE_SUSPENDED | EXTENDED_STARTUPINFO_PRESENT,
            nullptr,
            workingDirectory.empty() ? nullptr : workingDirectory.c_str(),
            &startup.StartupInfo,
            &process);
        DeleteProcThreadAttributeList(startup.lpAttributeList);
        CloseHandle(childInputRead);
        CloseHandle(childOutputWrite);
        CloseHandle(childErrorWrite);
        if (!created)
        {
            CloseHandle(job);
            Stop();
            return false;
        }
        const bool assigned = AssignProcessToJobObject(
            job, process.hProcess) != FALSE;
        const bool resumed = assigned
            && ResumeThread(process.hThread) != static_cast<DWORD>(-1);
        if (!assigned || !resumed)
        {
            // If assignment itself failed the suspended process is not a job
            // member, so TerminateJobObject alone would leak it forever.
            TerminateProcess(process.hProcess, 1);
            if (assigned) TerminateJobObject(job, 1);
            WaitForSingleObject(process.hProcess, 1000);
            CloseHandle(process.hThread);
            CloseHandle(process.hProcess);
            CloseHandle(job);
            Stop();
            return false;
        }
        implementation_->process = process.hProcess;
        implementation_->threadHandle = process.hThread;
        implementation_->job = job;
        implementation_->running.store(true);
        const HANDLE outputRead = implementation_->outputRead;
        const HANDLE errorRead = implementation_->errorRead;
        const HANDLE inputWrite = implementation_->inputWrite;
        implementation_->reader = std::thread(
            [this, outputRead]() { implementation_->ReaderMain(outputRead); });
        implementation_->errorReader = std::thread(
            [this, errorRead]() { implementation_->ErrorReaderMain(errorRead); });
        implementation_->writer = std::thread(
            [this, inputWrite]() { implementation_->WriterMain(inputWrite); });
        return true;
    }

    void BackendClient::Stop() noexcept
    {
        if (!implementation_) return;
        implementation_->expectedClose.store(true);
        if (implementation_->running.load())
        {
            try
            {
                Send(L"STOP");
            }
            catch (...)
            {
                // Terminating the bounded job below remains authoritative.
            }
        }
        if (implementation_->process)
        {
            const DWORD wait = WaitForSingleObject(implementation_->process, 1500);
            if (wait != WAIT_OBJECT_0)
            {
                if (implementation_->job)
                {
                    TerminateJobObject(implementation_->job, 1);
                }
                else
                {
                    TerminateProcess(implementation_->process, 1);
                }
                WaitForSingleObject(implementation_->process, 1000);
            }
        }
        // A PyInstaller bootloader can exit before one of its descendants.
        // Closing the kill-on-close job here releases any remaining pipe
        // writers before the reader threads are joined.
        if (implementation_->job)
        {
            CloseHandle(implementation_->job);
            implementation_->job = nullptr;
        }
        implementation_->running.store(false);
        try
        {
            std::lock_guard<std::mutex> guard(implementation_->writeMutex);
            implementation_->writeStopping = true;
            implementation_->writes.clear();
        }
        catch (...)
        {
            // Worker cancellation and handle closure still bound shutdown if
            // the standard library reports an unexpected lock failure.
        }
        implementation_->writeReady.notify_all();
        if (implementation_->writer.joinable())
        {
            CancelSynchronousIo(implementation_->writer.native_handle());
        }
        if (implementation_->reader.joinable())
        {
            CancelSynchronousIo(implementation_->reader.native_handle());
        }
        if (implementation_->errorReader.joinable())
        {
            CancelSynchronousIo(implementation_->errorReader.native_handle());
        }
        // The workers own stable copies of these HANDLE values.  Closing a
        // pipe while ReadFile/WriteFile is still executing on another thread
        // invalidates that HANDLE and used to create a shutdown race.  Cancel
        // the synchronous calls first, join every worker, and only then close
        // the underlying kernel objects.
        JoinNoThrow(implementation_->writer);
        JoinNoThrow(implementation_->reader);
        JoinNoThrow(implementation_->errorReader);
        if (implementation_->inputWrite)
        {
            CloseHandle(implementation_->inputWrite);
            implementation_->inputWrite = nullptr;
        }
        if (implementation_->outputRead)
        {
            CloseHandle(implementation_->outputRead);
            implementation_->outputRead = nullptr;
        }
        if (implementation_->errorRead)
        {
            CloseHandle(implementation_->errorRead);
            implementation_->errorRead = nullptr;
        }
        if (implementation_->threadHandle)
        {
            CloseHandle(implementation_->threadHandle);
            implementation_->threadHandle = nullptr;
        }
        if (implementation_->process)
        {
            CloseHandle(implementation_->process);
            implementation_->process = nullptr;
        }
    }

    bool BackendClient::Send(
        const std::wstring& command,
        const std::vector<std::wstring>& arguments,
        const std::wstring& requestId)
    {
        std::string line = EncodeField(command);
        if (!requestId.empty())
        {
            line.push_back('\t');
            line += EncodeField(L"@" + requestId);
        }
        for (const std::wstring& argument : arguments)
        {
            line.push_back('\t');
            line += EncodeField(argument);
        }
        line.push_back('\n');
        if (line.size() > MaximumProtocolLineBytes) return false;
        {
            std::lock_guard<std::mutex> guard(implementation_->writeMutex);
            if (!implementation_->running.load()
                || implementation_->writeStopping
                || implementation_->writes.size() >= MaximumPendingWrites)
            {
                return false;
            }
            implementation_->writes.push_back(std::move(line));
        }
        implementation_->writeReady.notify_one();
        return true;
    }

    bool BackendClient::TakeSnapshot(BackendSnapshot& snapshot)
    {
        std::lock_guard<std::mutex> guard(implementation_->dataMutex);
        if (!implementation_->snapshotPending) return false;
        snapshot = implementation_->snapshot;
        implementation_->snapshotPending = false;
        return true;
    }

    bool BackendClient::TakeMotion(BackendMotionBatch& batch)
    {
        std::lock_guard<std::mutex> guard(implementation_->dataMutex);
        if (!implementation_->motionPending) return false;
        batch.readings.clear();
        batch.readings.reserve(implementation_->motionTargets.size());
        for (const auto& [uid, target] : implementation_->motionTargets)
        {
            batch.readings.push_back({ uid, target });
        }
        implementation_->motionTargets.clear();
        implementation_->motionPending = false;
        return true;
    }

    bool BackendClient::TakePlan(BackendOptimizationPlan& plan)
    {
        std::lock_guard<std::mutex> guard(implementation_->dataMutex);
        if (!implementation_->planPending) return false;
        plan = implementation_->plan;
        implementation_->planPending = false;
        return true;
    }

    bool BackendClient::TakeHopPlan(BackendHopPlan& plan)
    {
        std::lock_guard<std::mutex> guard(implementation_->dataMutex);
        if (!implementation_->hopPlanPending) return false;
        plan = implementation_->hopPlan;
        implementation_->hopPlanPending = false;
        return true;
    }

    bool BackendClient::TakeEvent(BackendEvent& event)
    {
        std::lock_guard<std::mutex> guard(implementation_->dataMutex);
        if (implementation_->events.empty()) return false;
        event = std::move(implementation_->events.front());
        implementation_->events.pop_front();
        return true;
    }

    bool BackendClient::Running() const noexcept
    {
        return implementation_->running.load();
    }
}
