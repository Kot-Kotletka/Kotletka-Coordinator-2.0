#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>

#include "kotletka_coordinator_native_audit.h"

#include <atomic>
#include <algorithm>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <deque>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <mutex>
#include <sstream>
#include <thread>

namespace kotletka
{
    namespace
    {
        constexpr std::size_t MaximumQueuedRecords = 20000;
        constexpr std::size_t MaximumRetainedFiles = 40;
        constexpr std::uintmax_t MaximumRetainedBytes =
            128ULL * 1024ULL * 1024ULL;
        constexpr auto MaximumRetainedAge = std::chrono::hours(30 * 24);

        struct AuditRecord
        {
            std::uint64_t sequence{};
            FILETIME timestamp{};
            LARGE_INTEGER counter{};
            DWORD threadId{};
            std::wstring event;
            AuditFields fields;
        };

        std::wstring EnvironmentValue(const wchar_t* name)
        {
            const DWORD required = GetEnvironmentVariableW(name, nullptr, 0);
            if (required == 0) return L"";
            std::wstring value(required, L'\0');
            const DWORD written = GetEnvironmentVariableW(
                name, value.data(), static_cast<DWORD>(value.size()));
            if (written == 0 || written >= value.size()) return L"";
            value.resize(written);
            return value;
        }

        std::filesystem::path LogDirectory()
        {
            std::wstring root = EnvironmentValue(L"LOCALAPPDATA");
            if (root.empty())
            {
                wchar_t temporary[MAX_PATH]{};
                const DWORD length = GetTempPathW(MAX_PATH, temporary);
                if (length != 0 && length < MAX_PATH) root.assign(temporary, length);
            }
            if (root.empty()) root = L".";
            return std::filesystem::path(root)
                / L"Kotletka Coordinator 2.0" / L"logs";
        }

        std::wstring TimestampForFileName()
        {
            SYSTEMTIME time{};
            GetLocalTime(&time);
            wchar_t value[32]{};
            swprintf_s(
                value,
                L"%04u%02u%02u_%02u%02u%02u_%03u",
                time.wYear,
                time.wMonth,
                time.wDay,
                time.wHour,
                time.wMinute,
                time.wSecond,
                time.wMilliseconds);
            return value;
        }

        void PruneLogs(const std::filesystem::path& directory) noexcept
        {
            try
            {
                std::vector<std::filesystem::directory_entry> files;
                std::error_code error;
                for (const auto& entry : std::filesystem::directory_iterator(
                         directory,
                         error))
                {
                    if (error) break;
                    const std::wstring name = entry.path().filename().wstring();
                    if (entry.is_regular_file(error)
                        && !error
                        && name.rfind(L"native_ui_", 0) == 0
                        && entry.path().extension() == L".jsonl")
                    {
                        files.push_back(entry);
                    }
                    error.clear();
                }
                std::sort(
                    files.begin(),
                    files.end(),
                    [](const auto& left, const auto& right)
                    {
                        std::error_code leftError;
                        std::error_code rightError;
                        return left.last_write_time(leftError)
                            > right.last_write_time(rightError);
                    });

                const auto now = std::filesystem::file_time_type::clock::now();
                std::uintmax_t retainedBytes{};
                for (std::size_t index = 0; index < files.size(); ++index)
                {
                    std::error_code metadataError;
                    const auto modified = files[index].last_write_time(metadataError);
                    const std::uintmax_t size = metadataError
                        ? 0
                        : files[index].file_size(metadataError);
                    const bool expired = !metadataError
                        && now - modified > MaximumRetainedAge;
                    const bool overLimit = index >= MaximumRetainedFiles
                        || size > MaximumRetainedBytes - std::min(
                            retainedBytes,
                            MaximumRetainedBytes);
                    if (expired || overLimit)
                    {
                        std::error_code removeError;
                        std::filesystem::remove(files[index].path(), removeError);
                    }
                    else
                    {
                        retainedBytes += size;
                    }
                }
            }
            catch (...)
            {
                // Diagnostics retention must never affect application startup.
            }
        }

        std::wstring JsonEscape(const std::wstring& value)
        {
            std::wostringstream escaped;
            for (const wchar_t character : value)
            {
                switch (character)
                {
                case L'"': escaped << L"\\\""; break;
                case L'\\': escaped << L"\\\\"; break;
                case L'\b': escaped << L"\\b"; break;
                case L'\f': escaped << L"\\f"; break;
                case L'\n': escaped << L"\\n"; break;
                case L'\r': escaped << L"\\r"; break;
                case L'\t': escaped << L"\\t"; break;
                default:
                    if (character >= 0 && character < 0x20)
                    {
                        escaped << L"\\u"
                            << std::hex << std::setw(4) << std::setfill(L'0')
                            << static_cast<unsigned int>(character)
                            << std::dec << std::setfill(L' ');
                    }
                    else
                    {
                        escaped << character;
                    }
                    break;
                }
            }
            return escaped.str();
        }

        std::string Utf8(const std::wstring& value)
        {
            if (value.empty()) return {};
            const int required = WideCharToMultiByte(
                CP_UTF8, 0, value.data(), static_cast<int>(value.size()),
                nullptr, 0, nullptr, nullptr);
            if (required <= 0) return {};
            std::string result(static_cast<std::size_t>(required), '\0');
            WideCharToMultiByte(
                CP_UTF8, 0, value.data(), static_cast<int>(value.size()),
                result.data(), required, nullptr, nullptr);
            return result;
        }

        std::wstring IsoTimestamp(const FILETIME& timestamp)
        {
            SYSTEMTIME time{};
            FileTimeToSystemTime(&timestamp, &time);
            wchar_t value[40]{};
            swprintf_s(
                value,
                L"%04u-%02u-%02uT%02u:%02u:%02u.%03uZ",
                time.wYear,
                time.wMonth,
                time.wDay,
                time.wHour,
                time.wMinute,
                time.wSecond,
                time.wMilliseconds);
            return value;
        }
    }

    struct NativeAuditLog::Implementation
    {
        std::atomic<bool> running{ false };
        mutable std::mutex mutex;
        std::condition_variable wake;
        std::deque<AuditRecord> queue;
        std::thread writer;
        std::ofstream stream;
        std::wstring path;
        std::wstring applicationVersion;
        bool stopping{};
        std::uint64_t sequence{};
        std::uint64_t dropped{};
        LARGE_INTEGER startedCounter{};
        LARGE_INTEGER counterFrequency{};

        void Write(const AuditRecord& record)
        {
            const double elapsedMilliseconds = counterFrequency.QuadPart > 0
                ? static_cast<double>(record.counter.QuadPart - startedCounter.QuadPart)
                    * 1000.0 / static_cast<double>(counterFrequency.QuadPart)
                : 0.0;
            std::wostringstream json;
            json << L"{\"schema\":1"
                << L",\"timestamp\":\"" << IsoTimestamp(record.timestamp) << L"\""
                << L",\"elapsed_ms\":" << std::fixed << std::setprecision(3)
                << elapsedMilliseconds
                << L",\"sequence\":" << record.sequence
                << L",\"process_id\":" << GetCurrentProcessId()
                << L",\"thread_id\":" << record.threadId
                << L",\"frontend\":\"Direct2D\""
                << L",\"event\":\"" << JsonEscape(record.event) << L"\"";
            for (const auto& field : record.fields)
            {
                json << L",\"" << JsonEscape(field.first) << L"\":\""
                    << JsonEscape(field.second) << L"\"";
            }
            json << L"}\n";
            stream << Utf8(json.str());
        }

        void WriterMain()
        {
            for (;;)
            {
                std::deque<AuditRecord> pending;
                bool shouldStop{};
                {
                    std::unique_lock<std::mutex> lock(mutex);
                    wake.wait_for(
                        lock,
                        std::chrono::milliseconds(250),
                        [&]() { return stopping || !queue.empty(); });
                    pending.swap(queue);
                    shouldStop = stopping && pending.empty();
                }
                for (const AuditRecord& record : pending) Write(record);
                if (!pending.empty()) stream.flush();
                if (shouldStop) break;
            }
            stream.flush();
            stream.close();
            running.store(false);
        }
    };

    NativeAuditLog::NativeAuditLog() = default;

    NativeAuditLog::~NativeAuditLog()
    {
        Stop();
    }

    bool NativeAuditLog::Start(const std::wstring& applicationVersion)
    {
        if (implementation_ != nullptr && implementation_->running.load())
        {
            return true;
        }
        try
        {
            if (implementation_ == nullptr)
            {
                implementation_ = std::make_unique<Implementation>();
            }
            const std::filesystem::path directory = LogDirectory();
            std::filesystem::create_directories(directory);
            PruneLogs(directory);
            const std::filesystem::path path = directory / (
                L"native_ui_" + TimestampForFileName() + L"_"
                + std::to_wstring(GetCurrentProcessId()) + L".jsonl");
            implementation_->stream.open(path, std::ios::binary | std::ios::out);
            if (!implementation_->stream.is_open()) return false;
            implementation_->path = path.wstring();
            implementation_->applicationVersion = applicationVersion;
            implementation_->stopping = false;
            implementation_->sequence = 0;
            implementation_->dropped = 0;
            QueryPerformanceCounter(&implementation_->startedCounter);
            QueryPerformanceFrequency(&implementation_->counterFrequency);
            implementation_->running.store(true);
            implementation_->writer = std::thread(
                [this]() { implementation_->WriterMain(); });
            Event(
                L"session.start",
                {
                    { L"application_version", applicationVersion },
                    { L"log_path", implementation_->path },
                });
            return true;
        }
        catch (...)
        {
            if (implementation_ != nullptr)
            {
                implementation_->running.store(false);
            }
            return false;
        }
    }

    void NativeAuditLog::Event(
        const std::wstring& event,
        const AuditFields& fields) noexcept
    {
        if (implementation_ == nullptr || !implementation_->running.load()) return;
        try
        {
            AuditRecord record;
            GetSystemTimePreciseAsFileTime(&record.timestamp);
            QueryPerformanceCounter(&record.counter);
            record.threadId = GetCurrentThreadId();
            record.event = event;
            record.fields = fields;
            {
                std::lock_guard<std::mutex> guard(implementation_->mutex);
                if (implementation_->stopping) return;
                if (implementation_->queue.size() >= MaximumQueuedRecords)
                {
                    ++implementation_->dropped;
                    return;
                }
                record.sequence = ++implementation_->sequence;
                implementation_->queue.push_back(std::move(record));
            }
            implementation_->wake.notify_one();
        }
        catch (...)
        {
        }
    }

    void NativeAuditLog::Stop() noexcept
    {
        if (implementation_ == nullptr || !implementation_->running.load()) return;
        std::uint64_t dropped{};
        {
            std::lock_guard<std::mutex> guard(implementation_->mutex);
            dropped = implementation_->dropped;
        }
        Event(
            L"session.end",
            { { L"dropped_events", std::to_wstring(dropped) } });
        {
            std::lock_guard<std::mutex> guard(implementation_->mutex);
            implementation_->stopping = true;
        }
        implementation_->wake.notify_one();
        if (implementation_->writer.joinable()) implementation_->writer.join();
    }
}
