#pragma once

#include <windows.h>

#include <array>
#include <cstdint>
#include <memory>
#include <string>
#include <vector>

namespace kotletka
{
    constexpr UINT BackendSnapshotMessage = WM_APP + 0x222;
    constexpr UINT BackendEventMessage = WM_APP + 0x223;
    constexpr UINT BackendPlanMessage = WM_APP + 0x224;
    constexpr UINT BackendMotionMessage = WM_APP + 0x227;
    constexpr UINT BackendHopPlanMessage = WM_APP + 0x228;
    constexpr int BackendProtocolVersion = 6;
    constexpr std::uint32_t RequiredFirmwareAbi = 0x00010310;

    struct BackendChannel
    {
        int frequency{};
        int rssi{};
        bool hasRssi{};
    };

    struct BackendDongle
    {
        std::wstring uid;
        std::wstring serial;
        std::wstring role;
        std::wstring board;
        std::array<BackendChannel, 7> channels{};
        bool syncConfigured{};
        bool hasSyncConfigured{};
        std::wstring syncRuntimeState;
        int syncPhaseUs{};
        bool hasSyncPhase{};
        std::wstring usbDomain;
        std::wstring pairingState;
        int pairingRemainingSeconds{};
        bool hasPairingRemainingSeconds{};
        std::wstring error;
        bool readOnly{};
        std::wstring trackerLink;
        std::wstring trackerIdentity;
        std::wstring trackerSerial;
        std::wstring trackerIdentityError;
        // CAT hop-anchor plan (firmware 1.3.21+). The state and the
        // recommended anchor are computed by the backend planner from the
        // live table; the frontend only displays them.
        std::wstring hopSupport;
        std::wstring firmwareVersion;
        int hopAnchor{};
        bool hasHopAnchor{};
        int hopPlanAnchor{};
        bool hasHopPlanAnchor{};
        int hopCorrections{};
        bool hasHopCorrections{};
        std::wstring hopState;
        int hopRecommended{};
        bool hasHopRecommended{};
    };

    struct BackendSnapshot
    {
        std::uint64_t generation{};
        bool complete{ true };
        std::vector<BackendDongle> dongles;
    };

    struct BackendMotionReading
    {
        std::wstring uid;
        int target{};
    };

    struct BackendMotionBatch
    {
        std::vector<BackendMotionReading> readings;
    };

    struct BackendPlanAssignment
    {
        std::wstring uid;
        std::wstring serial;
        std::wstring plannedWatchmanId;
        std::array<int, 7> channels{};
        int syncPhaseUs{};
        bool changesIdentity{};
    };

    struct BackendOptimizationPlan
    {
        std::wstring token;
        bool includeFixed{};
        int fixedCount{};
        int baselineExactPairs{};
        int optimizedExactPairs{};
        int changedCount{};
        std::vector<BackendPlanAssignment> assignments;
    };

    struct BackendHopPlanRow
    {
        std::wstring uid;
        std::wstring serial;
        std::wstring usbDomain;
        int phaseUs{};
        bool hasPhase{};
        int measuredAnchor{};
        bool hasMeasuredAnchor{};
        int storedAnchor{};
        bool hasStoredAnchor{};
        int plannedAnchor{};
        bool hasPlannedAnchor{};
        std::wstring action;
        std::wstring state;
    };

    struct BackendHopPlan
    {
        std::wstring token;
        bool clear{};
        int writeCount{};
        std::array<int, 6> baselineCost{};
        std::array<int, 6> plannedCost{};
        std::vector<BackendHopPlanRow> rows;
    };

    struct BackendEvent
    {
        std::wstring kind;
        std::wstring operation;
        std::wstring requestId;
        std::wstring errorCode;
        std::wstring message;
        int protocolVersion{};
        std::wstring backendBuild;
        std::uint32_t firmwareAbi{};
        std::wstring sessionId;
        bool error{};
        // PROGRESS of a selected-CAT operation; empty stage otherwise.
        std::wstring stage;
        std::wstring stageUid;
        int stageIndex{};
        int stageTotal{};
        // Per mille of the work finished, and after the step in progress;
        // -1 while the amount of work is not known.
        int stageDone{ -1 };
        int stageGoal{ -1 };
    };

    class BackendClient final
    {
    public:
        BackendClient();
        ~BackendClient();
        BackendClient(const BackendClient&) = delete;
        BackendClient& operator=(const BackendClient&) = delete;

        bool Start(
            HWND notificationWindow,
            const std::wstring& workspace,
            bool allowDevelopmentFallback = false,
            bool diagnosticsEnabled = false);
        void Stop() noexcept;
        bool Send(
            const std::wstring& command,
            const std::vector<std::wstring>& arguments = {},
            const std::wstring& requestId = L"");
        bool TakeSnapshot(BackendSnapshot& snapshot);
        bool TakeMotion(BackendMotionBatch& batch);
        bool TakePlan(BackendOptimizationPlan& plan);
        bool TakeHopPlan(BackendHopPlan& plan);
        bool TakeEvent(BackendEvent& event);
        bool Running() const noexcept;

    private:
        struct Implementation;
        std::unique_ptr<Implementation> implementation_;
    };
}
