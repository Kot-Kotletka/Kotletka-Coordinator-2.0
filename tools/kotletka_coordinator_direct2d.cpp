#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>
#include <windowsx.h>
#include <shellapi.h>
#include <avrt.h>
#include <d2d1.h>
#include <d2d1_1.h>
#include <d3d11_1.h>
#include <dwmapi.h>
#include <dwrite.h>
#include <dxgi1_3.h>
#include <wincodec.h>

#include "kotletka_coordinator_backend.h"
#include "kotletka_coordinator_native_audit.h"
#include "kotletka_coordinator_version.h"

#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <deque>
#include <cwctype>
#include <initializer_list>
#include <functional>
#include <sstream>
#include <string>
#include <string_view>
#include <unordered_map>
#include <unordered_set>
#include <utility>
#include <vector>

#include <wrl/client.h>

using Microsoft::WRL::ComPtr;

namespace
{
    constexpr wchar_t WindowClassName[] = L"KotletkaCoordinatorDirect2D";
    constexpr wchar_t DragOverlayWindowClassName[] =
        L"KotletkaCoordinatorDragOverlay";
    constexpr wchar_t WindowTitle[] = L"Kotletka Coordinator 2.0";
    constexpr wchar_t SingleInstanceMutexName[] =
        L"Local\\KotletkaCoordinator2.SingleInstance";
    // Keep the native DWM frame, resize, Snap and system-menu behavior. After
    // custom title-bar initialization a single SWP_FRAMECHANGED recalculates
    // the client area through the stock caption.
    constexpr DWORD NativeWindowStyle =
        WS_CAPTION | WS_THICKFRAME | WS_SYSMENU
        | WS_MINIMIZEBOX | WS_MAXIMIZEBOX;
    constexpr int ApplicationIconResource = 1;
    constexpr int LogicalInitialWidth = 1024;
    constexpr int LogicalMinimumWidth = 1024;
    constexpr int InitialVisibleRows = 8;
    constexpr int MinimumVisibleRows = 4;
    constexpr int LogicalPageInset = 16;
    constexpr int LogicalToolbarHeight = 44;
    constexpr int LogicalTableHeaderHeight = 48;
    constexpr int LogicalTableRowHeight = 56;
    constexpr float LogicalTitleBarHeight = 34.0f;
    constexpr float LogicalCaptionButtonWidth = 46.0f;
    constexpr float LogicalThemeButtonWidth = 38.0f;
    constexpr float LogicalThemeButtonRadius = 13.0f;
    constexpr float ThemeIconStrokeWidth = 1.0f;
#if defined(KOTLETKA_ENABLE_TEST_HOOKS)
    constexpr UINT TestQueryMessage = WM_APP + 0x221;
    constexpr UINT TestPointerMessage = WM_APP + 0x225;
#endif
    constexpr UINT AnimationFrameMessage = WM_APP + 0x226;
    constexpr UINT_PTR AnimationTimerId = 0x4B01;
    constexpr UINT_PTR SpinnerTimerId = 0x4B03;
    constexpr UINT_PTR StartupRevealTimerId = 0x4B05;
    constexpr UINT AnimationFallbackIntervalMilliseconds = 15;
    constexpr UINT SpinnerIntervalMilliseconds = 16;
    constexpr UINT StartupRevealDelayMilliseconds = 1000;
    constexpr std::uint64_t PendingBeginTimeoutMilliseconds = 30'000;
    constexpr std::uint64_t MonitorRestartWindowMilliseconds = 60'000;
    constexpr std::size_t MaximumMonitorRestartsPerWindow = 2;
    constexpr double RowAnimationDurationSeconds = 0.165;
    // FLIP must advance by presented frames rather than consuming an
    // arbitrarily large wall-clock delay in one paint. Windows HID work or an
    // external CPU spike can delay the UI thread; the old absolute clock then
    // made only the rows participating in a reorder jump vertically.
    constexpr double RowAnimationMaximumFrameStepSeconds = 1.0 / 60.0;
    constexpr double ThemeAnimationDurationSeconds = 0.200;
    constexpr double ThemeAnimationImmediateLeadSeconds = 1.0 / 120.0;
    constexpr double ButtonBusyAnimationDurationSeconds = 0.140;
    constexpr float ButtonBusyAnimationEpsilon = 0.001f;
    constexpr double TrackerValueAnimationDurationSeconds = 0.160;
    constexpr double ChannelValueAnimationDurationSeconds = 0.160;
    constexpr double StatusValueAnimationDurationSeconds = 0.160;
    constexpr double SyncValueAnimationDurationSeconds = 0.160;
    constexpr double BackendUnavailableVisualDelaySeconds = 0.150;
    constexpr double MotionInterpolationDurationSeconds = 0.020;
    constexpr float MotionIntensityEpsilon = 0.0001f;
    constexpr float MotionHighlightMaximumOpacity = 0.45f;
    constexpr float DragAutoScrollEdge = 44.0f;
    constexpr wchar_t DwmRegistryPath[] =
        L"SOFTWARE\\Microsoft\\Windows\\DWM";
    constexpr wchar_t ThemeRegistryPath[] =
        L"SOFTWARE\\Kotletka\\Coordinator2";
    constexpr wchar_t ThemeRegistryValue[] = L"Theme";
    constexpr wchar_t WindowsThemeRegistryPath[] =
        L"SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Themes\\Personalize";
    constexpr wchar_t RuntimeDirectoryEnvironment[] =
        L"KOTLETKA_COORDINATOR_RUNTIME_DIRECTORY";

    std::wstring ApplicationDirectory();

    HRESULT ConfigureNativeTitleBar(
        HWND window,
        int* height,
        int* leftInset,
        int* rightInset) noexcept
    {
        if (!IsWindow(window)
            || height == nullptr
            || leftInset == nullptr
            || rightInset == nullptr)
        {
            return E_INVALIDARG;
        }

        const UINT dpi = std::max<UINT>(96, GetDpiForWindow(window));
        *height = MulDiv(
            static_cast<int>(LogicalTitleBarHeight),
            static_cast<int>(dpi),
            96);
        *leftInset = 0;
        *rightInset = MulDiv(
            static_cast<int>(
                LogicalCaptionButtonWidth * 3.0f + LogicalThemeButtonWidth),
            static_cast<int>(dpi),
            96);
        return S_OK;
    }

    HRESULT RemoveStockCaptionStyle(HWND window) noexcept
    {
        SetLastError(ERROR_SUCCESS);
        const LONG_PTR style = GetWindowLongPtrW(window, GWL_STYLE);
        DWORD error = GetLastError();
        if (style == 0 && error != ERROR_SUCCESS)
        {
            return HRESULT_FROM_WIN32(error);
        }

        SetLastError(ERROR_SUCCESS);
        const LONG_PTR previous = SetWindowLongPtrW(
            window,
            GWL_STYLE,
            style & ~static_cast<LONG_PTR>(WS_CAPTION));
        error = GetLastError();
        if (previous == 0 && error != ERROR_SUCCESS)
        {
            return HRESULT_FROM_WIN32(error);
        }
        return S_OK;
    }

    enum class Theme
    {
        Light,
        Dark
    };

    Theme currentTheme{ Theme::Light };

    struct ThemeColor
    {
        std::uint32_t light{};
        std::uint32_t dark{};

        operator std::uint32_t() const noexcept
        {
            return currentTheme == Theme::Dark ? dark : light;
        }
    };

    bool DarkThemeEnabled() noexcept
    {
        return currentTheme == Theme::Dark;
    }

    // Application palette. Each token describes one semantic role in both
    // themes; the few literal colors elsewhere belong to Windows caption
    // behavior rather than the product UI.
    // Neutral surfaces, text and borders use R=G=B in both themes. Accent
    // colours remain independent, so removing the blue cast does not desaturate
    // buttons, role badges, IMU feedback or the hop recommendation.
    constexpr ThemeColor Ink{ 0x181818, 0xF5F5F5 };
    constexpr ThemeColor InkSoft{ 0x404040, 0xD4D4D4 };
    constexpr ThemeColor Muted{ 0x707070, 0xA3A3A3 };
    constexpr ThemeColor MutedLight{ 0xA2A2A2, 0x737373 };
    constexpr ThemeColor Line{ 0xECECEC, 0x252525 };
    constexpr ThemeColor LineStrong{ 0xD4D4D4, 0x2D2D2D };
    constexpr ThemeColor WindowFrame{ 0xD4D4D4, 0x545454 };
    constexpr ThemeColor Canvas{ 0xF8F8F8, 0x131313 };
    constexpr ThemeColor Surface{ 0xFFFFFF, 0x1C1C1C };
    constexpr ThemeColor SurfaceSubtle{ 0xFAFAFA, 0x232323 };
    constexpr ThemeColor SurfaceMuted{ 0xF4F4F4, 0x2A2A2A };
    constexpr ThemeColor TitleBarSurface{ 0xF4F4F4, 0x1A1A1A };
    constexpr ThemeColor OnAccent{ 0xFFFFFF, 0xFAFAFA };
    constexpr ThemeColor Blue{ 0x2563EB, 0x2563EB };
    constexpr ThemeColor BlueHover{ 0x2159E1, 0x2159E1 };
    constexpr ThemeColor BluePressed{ 0x1D4ED8, 0x1D4ED8 };
    // Secondary buttons are as neutral as the table around them: blue is left
    // to primary actions, the CAT badge and the selection marker. Every
    // clickable surface answers the pointer in two even steps, hover and then
    // pressed, and an outline never changes hue.
    constexpr ThemeColor ButtonText = InkSoft;
    constexpr ThemeColor OutlineHover{ 0xF4F4F4, 0x2A2A2A };
    constexpr ThemeColor OutlinePressed{ 0xEAEAEA, 0x323232 };
    constexpr ThemeColor ButtonOutline{ 0xD4D4D4, 0x353535 };
    constexpr ThemeColor ButtonOutlineActive{ 0xD4D4D4, 0x404040 };
    constexpr ThemeColor MotionBlue{ 0xB2CCFF, 0x365B91 };

    // Selection is deliberately neutral.  Blue belongs to actions and to the
    // three-pixel selection marker; using it as the whole row background made
    // the role tints collapse into the selected state.
    constexpr ThemeColor RowSelected{ 0xFBFBFB, 0x242424 };
    constexpr ThemeColor RowHover{ 0xF9F9F9, 0x1F1F1F };

    // Role palette from the original Web design: blue CAT
    // and neutral gray STOCK. The selected row is neutral, so CAT remains distinct
    // from selection despite returning to its original blue identity.
    constexpr ThemeColor CatRoleText{ 0x0B5DFF, 0x60A5FA };
    constexpr ThemeColor CatRoleSoft{ 0xEDF4FF, 0x172841 };
    constexpr ThemeColor StockRoleText{ 0x6D6D6D, 0xB3B3B3 };
    constexpr ThemeColor StockRoleSoft{ 0xF1F1F1, 0x2C2C2C };

    constexpr ThemeColor Success{ 0x12B76A, 0x22C55E };
    constexpr ThemeColor Warning{ 0xF79009, 0xF59E0B };
    constexpr ThemeColor WarningText{ 0xB54708, 0xFBBF24 };
    constexpr ThemeColor WarningSoft{ 0xFFF4E5, 0x3A2B13 };
    constexpr ThemeColor ErrorText{ 0xB42318, 0xF87171 };
    constexpr ThemeColor ErrorBorder{ 0xFECDCA, 0x7F3035 };
    constexpr ThemeColor ErrorSoft{ 0xFEF3F2, 0x3B1D22 };

    constexpr ThemeColor BusyPrimary = BluePressed;
    constexpr ThemeColor BusySecondaryFill = SurfaceMuted;
    constexpr ThemeColor BusySecondaryBorder = LineStrong;
    constexpr ThemeColor BusySecondaryText = Muted;
    constexpr ThemeColor CaptionInk = InkSoft;
    constexpr ThemeColor ShadowInk{ 0x181818, 0x000000 };
    constexpr ThemeColor ScrollbarThumb{ MutedLight.light, LineStrong.dark };
    constexpr ThemeColor ScrollbarThumbHover{ MutedLight.light, 0x3A3A3A };
    constexpr ThemeColor ScrollbarThumbPressed{ MutedLight.light, 0x444444 };

    enum class Role
    {
        Cat,
        Stock = 2
    };

    enum class SyncAggregate
    {
        Off,
        Locked,
        Mixed,
        Fault
    };

    enum class Control
    {
        None,
        Optimize,
        Sync,
        BindAll,
        UnbindAll,
        Row,
        RowAction,
        ScrollbarThumb = 13,
        ScrollbarTrack,
        BackendNotice,
        BackendNoticeDismiss,
        HopPlan,
        Reset,
        RadioSelectAll,
        RadioItem,
        RadioSubmit,
        RadioCancel,
        RadioScroll,
        RadioBackdrop
    };

    struct HitResult
    {
        Control control{ Control::None };
        int row{ -1 };
        int item{ -1 };
    };

    struct Channel
    {
        std::wstring frequency;
        int rssi{};
        bool hasRssi{};
        std::wstring previousFrequency;
        int previousRssi{};
        bool previousHasRssi{};
        double valueTransitionStartedAt{};
        bool valueTransitionAnimating{};
    };

    struct StatusVisual
    {
        Role role{ Role::Cat };
        bool inactive{};
    };

    struct Dongle
    {
        std::wstring id;
        Role role{ Role::Cat };
        std::array<Channel, 7> channels{};
        std::wstring sync;
        std::wstring usb{ L"USB-8438" };
        std::wstring tracker;
        bool inactive{};
        bool readOnly{};
        std::wstring uid;
        std::wstring error;
        bool trackerConnected{};
        bool trackerIdentityFailed{};
        bool pairing{};
        std::wstring previousTracker;
        double trackerTransitionStartedAt{};
        bool trackerTransitionAnimating{};
        bool trackerTransitionHoldsActionBusy{};
        std::wstring previousSync;
        double syncTransitionStartedAt{};
        bool syncTransitionAnimating{};
        StatusVisual previousStatus{};
        double statusTransitionStartedAt{};
        bool statusTransitionAnimating{};
        float motionInterpolationStartIntensity{};
        float motionTargetIntensity{};
        float motionVisibleIntensity{};
        double motionInterpolationStartedAt{};
        // CAT hop-anchor plan exactly as the backend reports it. The state
        // and the recommended anchor come from the backend planner; nothing
        // here is calculated by the frontend. -1 means "not reported".
        std::wstring hopSupport;
        std::wstring hopState;
        std::wstring firmwareVersion;
        int hopAnchor{ -1 };
        int hopPlanAnchor{ -1 };
        int hopCorrections{ -1 };
        int hopRecommended{ -1 };
    };

    struct Fonts
    {
        ComPtr<IDWriteTextFormat> title;
        ComPtr<IDWriteTextFormat> bodyMedium;
        ComPtr<IDWriteTextFormat> smallText;
        ComPtr<IDWriteTextFormat> tiny;
        ComPtr<IDWriteTextFormat> channel;
        ComPtr<IDWriteTextFormat> dialogTitle;
        ComPtr<IDWriteTextFormat> dialogBody;
        ComPtr<IDWriteTextFormat> dialogMeta;
    };

    struct Layout
    {
        float width{};
        float height{};
        float hairline{ 1.0f };
        D2D1_RECT_F optimize{};
        D2D1_RECT_F sync{};
        D2D1_RECT_F hopPlan{};
        D2D1_RECT_F reset{};
        D2D1_RECT_F stats{};
        D2D1_RECT_F bindAll{};
        D2D1_RECT_F unbindAll{};
        D2D1_RECT_F table{};
        D2D1_RECT_F tableBody{};
        std::array<float, 9> columns{};
        float rowHeight{ 56.0f };
    };

    struct RowAnimation
    {
        std::wstring key;
        float startOffset{};
        double startedAt{};
    };

    struct FixedPerformanceSamples
    {
        static constexpr std::size_t Capacity = 4096;
        std::array<float, Capacity> values{};
        std::size_t count{};
        std::size_t dropped{};

        void Clear() noexcept
        {
            count = 0;
            dropped = 0;
        }

        void Add(double milliseconds) noexcept
        {
            if (!std::isfinite(milliseconds) || milliseconds < 0.0) return;
            if (count < values.size())
            {
                values[count++] = static_cast<float>(milliseconds);
            }
            else
            {
                ++dropped;
            }
        }
    };

    struct RowBitmapCache
    {
        std::size_t signature{};
        ComPtr<ID2D1Bitmap> bitmap;
    };

    struct BitmapCache
    {
        std::size_t signature{};
        ComPtr<ID2D1Bitmap> bitmap;
    };

    // Exact corner coverage of the rounded buttons, one atlas per Direct2D
    // resource domain: the window and the drag overlay own separate devices.
    struct CornerMaskCache
    {
        int radius{};
        ComPtr<ID2D1Bitmap> atlas;
    };

    struct TextLayoutKey
    {
        std::wstring text;
        IDWriteTextFormat* format{};
        int width1024{};
        int height1024{};
        DWRITE_TEXT_ALIGNMENT alignment{ DWRITE_TEXT_ALIGNMENT_LEADING };

        bool operator==(const TextLayoutKey& other) const noexcept
        {
            return text == other.text
                && format == other.format
                && width1024 == other.width1024
                && height1024 == other.height1024
                && alignment == other.alignment;
        }
    };

    struct TextLayoutKeyHasher
    {
        std::size_t operator()(const TextLayoutKey& key) const noexcept
        {
            std::size_t signature = std::hash<std::wstring>{}(key.text);
            const auto mix = [&](std::size_t value)
            {
                signature ^= value + 0x9E3779B97F4A7C15ULL
                    + (signature << 6U) + (signature >> 2U);
            };
            mix(std::hash<IDWriteTextFormat*>{}(key.format));
            mix(static_cast<std::size_t>(key.width1024));
            mix(static_cast<std::size_t>(key.height1024));
            mix(static_cast<std::size_t>(key.alignment));
            return signature;
        }
    };

    struct ScrollbarGeometry
    {
        bool visible{};
        D2D1_RECT_F track{};
        D2D1_RECT_F thumb{};
        D2D1_RECT_F hitTrack{};
        D2D1_RECT_F hitThumb{};
        float scrollTravel{};
        float thumbTravel{};
    };

    struct PendingAction
    {
        std::wstring requestId;
        std::wstring operation;
        std::wstring deviceKey;
        std::uint64_t queuedAtMilliseconds{};
        std::uint64_t eligibleAtMilliseconds{};
        std::uint64_t begunAtMilliseconds{};
        bool begun{};
        // Snapshot data may arrive one message before the terminal OK. Keep
        // the pre-command presentation so that intermediate model updates do
        // not leak into a control which is still visibly busy.
        std::vector<Dongle> visualBefore;
        SyncAggregate syncAggregateBefore{ SyncAggregate::Off };
    };

    struct ThemeAnimation
    {
        float value{};
        float from{};
        float target{};
        double startedAt{};
        double duration{ ThemeAnimationDurationSeconds };
        bool animating{};
    };

    struct ButtonBusyAnimation
    {
        float value{};
        float from{};
        bool targetBusy{};
        bool animating{};
        double startedAt{};
        std::uint64_t lastSeenFrame{};
        // A busy control owns one stable label and palette. Authoritative
        // snapshots may update the eventual result underneath, but cannot
        // recolour or relabel a spinner that is already visible.
        bool semanticHeld{};
        std::wstring heldText;
        bool heldPrimary{};
    };

    struct AuthoritativeState
    {
        std::wstring backendSessionId;
        std::uint64_t snapshotGeneration{};
        bool completeSnapshotReceived{};
        bool preservePresentationUntilComplete{};
        SyncAggregate syncAggregate{ SyncAggregate::Off };
        kotletka::BackendSnapshot snapshot;
    };

    struct PresentationState
    {
        // This is a projection of AuthoritativeState plus visual transitions.
        // Device truth is never written here by a click handler.
        SyncAggregate syncAggregate{ SyncAggregate::Locked };
        std::vector<Dongle> dongles;
    };

    struct PendingOperations
    {
        // Commands live here from local enqueue through their correlated
        // backend terminal. They may hold presentation, but never overwrite
        // AuthoritativeState.
        std::vector<PendingAction> actions;
        // Frequency preview, confirmation and apply/discard form one visual
        // operation even though they use two backend commands.
        bool optimizationWorkflowActive{};
        // Hop-plan preview, confirmation and apply/discard are likewise one
        // visual operation spanning two backend commands.
        bool hopPlanWorkflowActive{};
        // Unlike the short-lived PAIR_ALL command request, this state covers
        // the complete group search. It ends only after every authoritative
        // SEARCHING row has disappeared.
        bool pairAllActive{};
        // A PAIR accepted without an immediately readable snapshot remains
        // busy until the next authoritative generation resolves its state.
        std::unordered_set<std::wstring> pairingAwaitingSnapshot;
    };

    enum class RadioStep { Waiting, Active, Checking, Done };

    struct RadioDialogEntry
    {
        // note and enabled follow the live table while the user is choosing.
        std::wstring uid, serial, note;
        bool enabled{}, selected{}, unchanged{};
        RadioStep step{};
    };

    // Keyboard focus in the CAT chooser: -2 nothing, -1 "Select all",
    // 0..n-1 a CAT row, n "Cancel", n+1 the main button.
    constexpr int RadioFocusNone = -2;

    struct RadioDialogState
    {
        bool open{}, reset{}, busy{}, done{}, keyboardFocus{}, scrollbarDragging{};
        int focus{ RadioFocusNone };
        float scroll{};
        float scrollbarDragOffset{};
        std::wstring requestId, stage;
        int stageIndex{}, stageTotal{};
        double stageDone{ -1.0 }, stageGoal{ -1.0 }, stageAt{}, startedAt{}, frameAt{}, bar{};
        // The full bar is shown for a moment before the list is called done.
        double finishAt{};
        // So is the full bar of the calculation, before the writing starts over.
        double planFullUntil{};
        float resizeFrom{};
        double resizeStartedAt{};
        std::vector<RadioDialogEntry> entries;
    };

    struct ApplicationState
    {
        HINSTANCE instance{};
        HWND window{};
        UINT dpi{ 96 };
        bool customTitleBar{};
        bool windowActive{ true };
        std::uint32_t activeTopBorderColor{ WindowFrame };
        std::uint32_t inactiveTopBorderColor{ WindowFrame };
        bool mouseTracking{};
        int titleBarHeight{};
        int titleBarLeftInset{};
        int titleBarRightInset{};
        int titleBarRegionWidth{ -1 };
        UINT titleBarRegionDpi{};
        bool titleBarRegionZoomed{};
#if defined(KOTLETKA_ENABLE_TEST_HOOKS)
        std::uint64_t titleBarRegionUpdateCount{};
#endif
        int hoveredCaptionPart{ -1 };
        int pressedCaptionPart{ -1 };
        int hoveredRow{ -1 };
        HitResult hoveredControl{};
        HitResult pressedControl{};
        // A held control looks pressed only while the pointer is over it.
        bool pressedInside{};
        int selectedRow{ 1 };
        float tableScrollOffset{};
        bool scrollbarDragging{};
        float scrollbarDragOffset{};
        ThemeAnimation themeAnimation;
        bool themePreferenceDirty{};
        bool themeNativeUpdatePending{};
        int dragCandidate{ -1 };
        bool dragging{};
        bool syntheticDragTransaction{};
        bool rowOrderDirty{};
        // Keep absent receivers in the ordering model. The visible row vector
        // is only the current projection of a backend snapshot; deriving order
        // from it made a briefly missing receiver look new and append at the
        // bottom when it returned.
        std::vector<std::wstring> stableRowOrder;
        bool stableRowOrderInitializedFromComplete{};
        int dragOriginRow{ -1 };
        D2D1_POINT_2F dragStart{};
        D2D1_POINT_2F pointer{};
        AuthoritativeState authoritative;
        PresentationState presentation;
        PendingOperations pending;
        RadioDialogState radioDialog;
        // A refused hop-plan command is reported after the backend event
        // queue has been drained, never from inside that loop.
        std::wstring hopPlanFailureNotice;
#if defined(KOTLETKA_ENABLE_TEST_HOOKS)
        bool previewMode{};
        bool testHooks{};
        bool trackerRetargetClockChanged{};
        std::wstring testHopPlanPrompt;
        bool testHopPlanConfirm{};
        int testHopPlanWrites{};
#endif
        bool diagnosticsEnabled{};
#if defined(KOTLETKA_ENABLE_TEST_HOOKS)
        bool allowDevelopmentBackend{};
#endif
        std::wstring backendWorkspace;
        bool dragOverlayRequested{};
        bool dragOverlayActive{};
        bool dragOverlayVisible{};
        bool dragOverlaySuppressed{};
        HRESULT dragOverlayLastHresult{ S_OK };
#if defined(KOTLETKA_ENABLE_TEST_HOOKS)
        // SendMessage-based interaction tests do not own the physical mouse
        // button.  Remember their declared state so an unrelated real
        // WM_MOUSEMOVE generated when the overlay is shown cannot terminate a
        // deterministic synthetic drag transaction.
        bool testSyntheticLeftButtonDown{};
        bool testSyntheticCaptureOwned{};
#endif
        bool backendReady{};
        double backendUnavailableStartedAt{};
        std::deque<std::uint64_t> monitorRestartTicks;
        bool backendError{};
        std::wstring backendMessage;
        std::wstring backendErrorOperation;
        std::wstring backendErrorRequestId;
        std::wstring backendErrorDeviceKey;
        bool startupRevealPending{};
        int startupShowCommand{ SW_SHOWNORMAL };
        // The window is as tall as the dongles need, from MinimumVisibleRows
        // to InitialVisibleRows, until the user sizes it.
        bool windowHeightFollowsRows{ true };
        bool fittingWindowHeight{};
        int fittedWindowHeight{};
#if defined(KOTLETKA_ENABLE_TEST_HOOKS)
        bool startupCloakSucceeded{};
        bool startupFirstFramePrepared{};
        bool startupUncloakSucceeded{};
#endif
        ComPtr<IDWriteTextLayout> backendNoticeTextLayout;
        float backendNoticeTextLayoutWidth{};
        std::uint64_t nextRequestId{ 1 };
        std::unordered_map<std::uint64_t, ButtonBusyAnimation>
            buttonBusyAnimations;
        std::uint64_t buttonBusyAnimationFrame{};
        std::vector<RowAnimation> rowAnimations;
        std::unordered_map<std::wstring, std::size_t> dongleIndexByUid;
        std::unordered_map<std::wstring, int> latestMotionTargetByUid;
        double rowAnimationClockSeconds{};
        double rowAnimationWallSeconds{};
        bool rowAnimationClockReady{};
        kotletka::BackendSnapshot deferredBackendSnapshot;
        bool hasDeferredBackendSnapshot{};
        std::uint64_t deferredBackendSnapshotCount{};
        bool dragPerformanceActive{};
        double dragPerformanceStartedAt{};
        double dragPerformanceLastFrameAt{};
        std::uint64_t dragPerformanceStartFrame{};
        std::uint64_t dragPerformanceStartBackendDeferrals{};
        std::vector<double> dragPerformanceFrameIntervals;
        FixedPerformanceSamples dragClockScheduleMilliseconds;
        FixedPerformanceSamples dragClockWaitMilliseconds;
        FixedPerformanceSamples dragDispatchMilliseconds;
        FixedPerformanceSamples dragRenderCpuMilliseconds;
        FixedPerformanceSamples dragEndDrawMilliseconds;
        FixedPerformanceSamples dragPresentMilliseconds;
        FixedPerformanceSamples dragPointerMessageIntervals;
        FixedPerformanceSamples dragPointerAgeMilliseconds;
        FixedPerformanceSamples dragCursorDeltaDip;
        double dragLastPointerMessageAt{};
        D2D1_POINT_2F dragLastPointerPosition{};
        bool dragLastPointerPositionValid{};
        bool profileAnimationFrameRender{};
        HANDLE animationFrameThread{};
        HANDLE animationFrameEvent{};
        alignas(8) volatile LONG64 animationFrameRequestedCounter{};
        alignas(8) volatile LONG64 animationFramePostedCounter{};
        alignas(8) volatile LONG64 animationFrameClockScheduleTicks{};
        alignas(8) volatile LONG64 animationFrameClockWaitTicks{};
        volatile LONG animationFramePending{};
        volatile LONG animationFrameStopping{};
        volatile LONG animationClockMmcssActive{};
        volatile LONG animationClockMmcssPriorityRaised{};
        volatile LONG animationClockMmcssLastError{ ERROR_SUCCESS };
        bool animationUiPriorityRaised{};
        int animationUiOriginalPriority{ THREAD_PRIORITY_NORMAL };
        HANDLE animationMmcssHandle{};
        DWORD animationMmcssTaskIndex{};
        DWORD animationMmcssLastError{ ERROR_SUCCESS };
        bool animationMmcssAttempted{};
        bool animationMmcssPriorityRaised{};
        bool animationFallbackTimerRunning{};
        bool spinnerTimerRunning{};
        Layout layout{};
        kotletka::BackendClient backend;
        kotletka::NativeAuditLog audit;
        ComPtr<ID2D1Factory1> d2dFactory;
        ComPtr<IDWriteFactory> writeFactory;
        ComPtr<IWICImagingFactory> wicFactory;
        ComPtr<ID2D1RenderTarget> target;
        ComPtr<ID2D1HwndRenderTarget> hwndTarget;
        HWND dragOverlayWindow{};
        ComPtr<ID3D11Device> dragOverlayD3dDevice;
        ComPtr<ID3D11DeviceContext> dragOverlayD3dContext;
        ComPtr<ID2D1Device> dragOverlayD2dDevice;
        ComPtr<ID2D1DeviceContext> dragOverlayD2dContext;
        ComPtr<IDXGISwapChain2> dragOverlaySwapChain;
        ComPtr<ID2D1Bitmap1> dragOverlayTargetBitmap;
        ComPtr<ID2D1SolidColorBrush> dragOverlayBrush;
        HANDLE dragOverlayFrameLatencyWaitableObject{};
        UINT dragOverlayPixelWidth{};
        UINT dragOverlayPixelHeight{};
        ID2D1RenderTarget* drawingTargetOverride{};
        ID2D1SolidColorBrush* drawingBrushOverride{};
        std::unordered_map<std::wstring, RowBitmapCache> rowBitmapCache;
        BitmapCache motionChromeBitmapCache;
        std::unordered_map<
            TextLayoutKey,
            ComPtr<IDWriteTextLayout>,
            TextLayoutKeyHasher> textLayoutCache;
        std::deque<TextLayoutKey> textLayoutOrder;
        std::uint64_t fullFrameDrawCount{};
#if defined(KOTLETKA_ENABLE_TEST_HOOKS)
        std::uint64_t rowBitmapBuildCount{};
        std::uint64_t rowBitmapDrawCount{};
        std::uint64_t regionBitmapBuildCount{};
        std::uint64_t regionBitmapDrawCount{};
        std::uint64_t skippedDragMouseMoveCount{};
#endif
        ComPtr<ID2D1SolidColorBrush> brush;
        ComPtr<ID2D1Layer> tableBottomClipLayer;
        ComPtr<ID2D1RoundedRectangleGeometry> tableInnerClipGeometry;
        D2D1_RECT_F tableInnerClipRectangle{};
        float tableInnerClipRadius{ -1.0f };
        ComPtr<ID2D1PathGeometry> tableCornerMaskGeometry;
        ComPtr<ID2D1PathGeometry> tableOuterCornerMaskGeometry;
        ComPtr<ID2D1PathGeometry> tableCornerFrameGeometry;
        float tableCornerMaskInset{ -1.0f };
        ComPtr<ID2D1Bitmap> icon;
        ComPtr<ID2D1StrokeStyle> themeIconStrokeStyle;
        ComPtr<ID2D1Bitmap> panelShadow;
        CornerMaskCache buttonCorners;
        CornerMaskCache dragOverlayButtonCorners;
        Fonts fonts;
    };

    ApplicationState state;

    HRESULT Render();

    bool PointerCaptureOwned(HWND window) noexcept
    {
        if (GetCapture() == window) return true;
#if defined(KOTLETKA_ENABLE_TEST_HOOKS)
        // SendMessage-based tests deliberately stay in the background so they
        // cannot steal the user's real mouse. A test-only logical flag is
        // therefore the capture authority for the synthetic transaction.
        return state.testHooks && state.testSyntheticCaptureOwned;
#else
        return false;
#endif
    }

    void AcquirePointerCapture(HWND window) noexcept
    {
        SetCapture(window);
#if defined(KOTLETKA_ENABLE_TEST_HOOKS)
        if (state.testHooks
            && (state.testSyntheticLeftButtonDown
                || state.syntheticDragTransaction))
        {
            state.testSyntheticCaptureOwned = true;
        }
#endif
    }

    void ReleasePointerCapture(HWND window) noexcept
    {
#if defined(KOTLETKA_ENABLE_TEST_HOOKS)
        state.testSyntheticCaptureOwned = false;
#endif
        if (GetCapture() == window) ReleaseCapture();
    }

#if defined(KOTLETKA_ENABLE_TEST_HOOKS)
    bool PreviewMode() noexcept
    {
        return state.previewMode;
    }

    bool AllowDevelopmentBackend() noexcept
    {
        return state.allowDevelopmentBackend;
    }
#else
    constexpr bool PreviewMode() noexcept
    {
        return false;
    }

    constexpr bool AllowDevelopmentBackend() noexcept
    {
        return false;
    }
#endif

    void ScheduleRowAnimationFrame();
    void AdvanceDragAutoScrollFrame();
    void UpdateAnimationUiPriority();
    void DiscardDeviceResources();
    std::wstring DongleKey(const Dongle& dongle);
    void RebuildDongleIndex();
    void UpdateSpinnerTimer();
    void SetBackendReady(bool ready);
    void BeginCommittedPresentationTransition(const PendingAction& action);

    ID2D1RenderTarget* DrawingTarget()
    {
        return state.drawingTargetOverride != nullptr
            ? state.drawingTargetOverride
            : state.target.Get();
    }

    std::uint8_t BlendChannel(
        std::uint8_t foreground,
        std::uint8_t background,
        unsigned int weight,
        unsigned int scale)
    {
        return static_cast<std::uint8_t>(
            (static_cast<unsigned int>(foreground) * weight
             + static_cast<unsigned int>(background) * (scale - weight)
             + scale / 2)
            / scale);
    }

    std::uint32_t BlendColors(
        std::uint32_t foreground,
        std::uint32_t background,
        unsigned int weight,
        unsigned int scale)
    {
        const auto channel = [](std::uint32_t color, int shift)
        {
            return static_cast<std::uint8_t>((color >> shift) & 0xFF);
        };
        return
            (static_cast<std::uint32_t>(BlendChannel(
                channel(foreground, 16), channel(background, 16), weight, scale)) << 16)
            | (static_cast<std::uint32_t>(BlendChannel(
                channel(foreground, 8), channel(background, 8), weight, scale)) << 8)
            | static_cast<std::uint32_t>(BlendChannel(
                channel(foreground, 0), channel(background, 0), weight, scale));
    }

    bool ReadRegistryDword(
        const wchar_t* path,
        const wchar_t* valueName,
        DWORD* value)
    {
        DWORD valueSize = sizeof(*value);
        return RegGetValueW(
                   HKEY_CURRENT_USER,
                   path,
                   valueName,
                   RRF_RT_REG_DWORD,
                   nullptr,
                   value,
                   &valueSize)
            == ERROR_SUCCESS;
    }

    bool ReadDwmDword(const wchar_t* valueName, DWORD* value)
    {
        return ReadRegistryDword(DwmRegistryPath, valueName, value);
    }

    Theme LoadPreferredTheme()
    {
        DWORD stored{};
        if (ReadRegistryDword(ThemeRegistryPath, ThemeRegistryValue, &stored)
            && stored <= 1)
        {
            return stored == 1 ? Theme::Dark : Theme::Light;
        }

        DWORD appsUseLightTheme{ 1 };
        if (ReadRegistryDword(
                WindowsThemeRegistryPath,
                L"AppsUseLightTheme",
                &appsUseLightTheme))
        {
            return appsUseLightTheme == 0 ? Theme::Dark : Theme::Light;
        }
        return Theme::Light;
    }

    bool StoreThemePreference(Theme theme)
    {
        const DWORD value = theme == Theme::Dark ? 1U : 0U;
        return RegSetKeyValueW(
                   HKEY_CURRENT_USER,
                   ThemeRegistryPath,
                   ThemeRegistryValue,
                   REG_DWORD,
                   &value,
                   sizeof(value))
            == ERROR_SUCCESS;
    }

    void ApplyDwmThemeAttribute()
    {
        if (!IsWindow(state.window)) return;
        const BOOL dark = DarkThemeEnabled() ? TRUE : FALSE;
        // Windows 10 1903+ uses attribute 20. Attribute 19 is the compatible
        // fallback for older Windows 10 builds whose SDK used the provisional
        // ordinal.
        constexpr DWORD ImmersiveDarkMode = 20;
        constexpr DWORD ImmersiveDarkModeBefore20H1 = 19;
        HRESULT result = DwmSetWindowAttribute(
            state.window,
            static_cast<DWMWINDOWATTRIBUTE>(ImmersiveDarkMode),
            &dark,
            sizeof(dark));
        if (FAILED(result))
        {
            DwmSetWindowAttribute(
                state.window,
                static_cast<DWMWINDOWATTRIBUTE>(ImmersiveDarkModeBefore20H1),
                &dark,
                sizeof(dark));
        }
    }

    std::uint32_t CalculateActiveTopBorderColor()
    {
        DWORD colorPrevalence{};
        DWORD colorizationColor{};
        DWORD colorizationColorBalance{};
        if (ReadDwmDword(L"ColorPrevalence", &colorPrevalence)
            && colorPrevalence == 1
            && ReadDwmDword(L"ColorizationColor", &colorizationColor)
            && ReadDwmDword(
                L"ColorizationColorBalance",
                &colorizationColorBalance))
        {
            if (colorizationColorBalance > 100)
            {
                colorizationColorBalance = 80;
            }
            return BlendColors(
                colorizationColor & 0x00FFFFFF,
                0xD9D9D9,
                colorizationColorBalance,
                100);
        }

        // Chromium's Windows 10 fallback: #262626 at 0xA8 alpha,
        // flattened over this application's opaque title-bar surface.
        return BlendColors(0x262626, TitleBarSurface, 0xA8, 0xFF);
    }

    std::uint32_t CalculateInactiveTopBorderColor()
    {
        // Chromium uses #555555 at 0x80 alpha for its inactive top pixel.
        return BlendColors(0x555555, TitleBarSurface, 0x80, 0xFF);
    }

    void RefreshTopBorderColors()
    {
        state.activeTopBorderColor = CalculateActiveTopBorderColor();
        state.inactiveTopBorderColor = CalculateInactiveTopBorderColor();
        if (IsWindow(state.window))
        {
            InvalidateRect(state.window, nullptr, FALSE);
        }
    }

    void ApplyPendingNativeThemeUpdate()
    {
        if (!state.themeNativeUpdatePending) return;
        state.themeNativeUpdatePending = false;
        ApplyDwmThemeAttribute();
        RefreshTopBorderColors();
    }

    double AnimationTimeSeconds()
    {
        static const double inverseFrequency = []
        {
            LARGE_INTEGER frequency{};
            QueryPerformanceFrequency(&frequency);
            return 1.0 / static_cast<double>(frequency.QuadPart);
        }();
        LARGE_INTEGER counter{};
        QueryPerformanceCounter(&counter);
        return static_cast<double>(counter.QuadPart) * inverseFrequency;
    }

    LONGLONG PerformanceCounterValue() noexcept
    {
        LARGE_INTEGER counter{};
        QueryPerformanceCounter(&counter);
        return counter.QuadPart;
    }

    double PerformanceTicksToMilliseconds(LONGLONG ticks) noexcept
    {
        static const double millisecondsPerTick = []
        {
            LARGE_INTEGER frequency{};
            QueryPerformanceFrequency(&frequency);
            return 1000.0 / static_cast<double>(frequency.QuadPart);
        }();
        return static_cast<double>(std::max<LONGLONG>(0, ticks))
            * millisecondsPerTick;
    }

    std::wstring ControlName(Control control)
    {
        switch (control)
        {
        case Control::Optimize: return L"Optimize";
        case Control::Reset: return L"Reset";
        case Control::RadioSelectAll: return L"RadioSelectAll";
        case Control::RadioItem: return L"RadioItem";
        case Control::RadioSubmit: return L"RadioSubmit";
        case Control::RadioCancel: return L"RadioCancel";
        case Control::RadioScroll: return L"RadioScroll";
        case Control::RadioBackdrop: return L"RadioBackdrop";
        case Control::HopPlan: return L"HopPlan";
        case Control::Sync: return L"Sync";
        case Control::BindAll: return L"BindAll";
        case Control::UnbindAll: return L"UnbindAll";
        case Control::Row: return L"Row";
        case Control::RowAction: return L"RowAction";
        case Control::ScrollbarThumb: return L"ScrollbarThumb";
        case Control::ScrollbarTrack: return L"ScrollbarTrack";
        case Control::BackendNotice: return L"BackendNotice";
        case Control::BackendNoticeDismiss: return L"BackendNoticeDismiss";
        default: return L"None";
        }
    }

    void Audit(
        const std::wstring& event,
        const kotletka::AuditFields& fields = {}) noexcept
    {
        if (!state.diagnosticsEnabled) return;
        state.audit.Event(event, fields);
    }

    void FitWindowHeightToRows();

    void RevealStartupWindow(const wchar_t* reason)
    {
        if (!state.startupRevealPending || !IsWindow(state.window)) return;
        KillTimer(state.window, StartupRevealTimerId);
        // The dongles are known by now, so the window opens at their height.
        FitWindowHeightToRows();

        // ID2D1HwndRenderTarget is not required to allocate/present a surface
        // for a hidden HWND. Make the HWND visible to Direct2D while DWM keeps
        // the complete top-level window cloaked, render one full frame, then
        // uncloak it. DWM therefore never composes the native frame or the
        // uninitialised client area as standalone startup frames.
        BOOL cloak = TRUE;
        const HRESULT cloakResult = DwmSetWindowAttribute(
            state.window,
            DWMWA_CLOAK,
            &cloak,
            sizeof(cloak));

        state.startupRevealPending = false;
        ShowWindow(state.window, state.startupShowCommand);

        HRESULT firstFrameResult = Render();
        if (firstFrameResult == D2DERR_RECREATE_TARGET
            || firstFrameResult == DXGI_ERROR_DEVICE_REMOVED
            || firstFrameResult == DXGI_ERROR_DEVICE_RESET)
        {
            firstFrameResult = Render();
        }
        const bool firstFramePrepared = SUCCEEDED(firstFrameResult);
#if defined(KOTLETKA_ENABLE_TEST_HOOKS)
        state.startupCloakSucceeded = SUCCEEDED(cloakResult);
        state.startupFirstFramePrepared = firstFramePrepared;
#endif
        if (firstFramePrepared)
        {
            ValidateRect(state.window, nullptr);
        }

        HRESULT flushResult = S_FALSE;
        HRESULT uncloakResult = S_FALSE;
        if (SUCCEEDED(cloakResult))
        {
            flushResult = DwmFlush();
            cloak = FALSE;
            uncloakResult = DwmSetWindowAttribute(
                state.window,
                DWMWA_CLOAK,
                &cloak,
                sizeof(cloak));
        }
#if defined(KOTLETKA_ENABLE_TEST_HOOKS)
        state.startupUncloakSucceeded = SUCCEEDED(uncloakResult);
#endif

        // A DWM implementation without cloaking support still gets the old,
        // safe paint path. Likewise, a rare device-loss failure is recovered
        // after the window becomes visible instead of leaving a blank client.
        if (FAILED(cloakResult) || !firstFramePrepared || FAILED(uncloakResult))
        {
            InvalidateRect(state.window, nullptr, FALSE);
            UpdateWindow(state.window);
        }
        Audit(
            L"application.window_revealed",
            {
                { L"reason", reason == nullptr ? L"" : reason },
                { L"cloak_hresult", std::to_wstring(
                    static_cast<long long>(cloakResult)) },
                { L"first_frame_prepared", firstFramePrepared ? L"1" : L"0" },
                { L"first_frame_hresult", std::to_wstring(
                    static_cast<long long>(firstFrameResult)) },
                { L"flush_hresult", std::to_wstring(
                    static_cast<long long>(flushResult)) },
                { L"uncloak_hresult", std::to_wstring(
                    static_cast<long long>(uncloakResult)) },
                { L"frame_count", std::to_wstring(state.fullFrameDrawCount) },
            });
    }

    void RaiseAnimationUiPriority()
    {
        if (!state.animationUiPriorityRaised)
        {
            const int current = GetThreadPriority(GetCurrentThread());
            state.animationUiOriginalPriority = current == THREAD_PRIORITY_ERROR_RETURN
                ? THREAD_PRIORITY_NORMAL
                : current;
            if (SetThreadPriority(GetCurrentThread(), THREAD_PRIORITY_ABOVE_NORMAL))
            {
                state.animationUiPriorityRaised = true;
            }
        }

        if (!state.animationMmcssAttempted)
        {
            state.animationMmcssAttempted = true;
            state.animationMmcssTaskIndex = 0;
            SetLastError(ERROR_SUCCESS);
            state.animationMmcssHandle = AvSetMmThreadCharacteristicsW(
                L"Games",
                &state.animationMmcssTaskIndex);
            if (state.animationMmcssHandle == nullptr)
            {
                state.animationMmcssLastError = GetLastError();
            }
            else if (AvSetMmThreadPriority(
                    state.animationMmcssHandle,
                    AVRT_PRIORITY_HIGH))
            {
                state.animationMmcssLastError = ERROR_SUCCESS;
                state.animationMmcssPriorityRaised = true;
            }
            else
            {
                // The MMCSS task remains active even if the optional relative
                // priority adjustment is unavailable on a particular Windows
                // build.  Retain the handle and always revert it explicitly.
                state.animationMmcssLastError = GetLastError();
            }
        }
    }

    void RestoreAnimationUiPriority()
    {
        if (state.animationMmcssHandle != nullptr)
        {
            if (!AvRevertMmThreadCharacteristics(state.animationMmcssHandle)
                && state.animationMmcssLastError == ERROR_SUCCESS)
            {
                state.animationMmcssLastError = GetLastError();
            }
            state.animationMmcssHandle = nullptr;
        }
        state.animationMmcssTaskIndex = 0;
        state.animationMmcssAttempted = false;
        state.animationMmcssPriorityRaised = false;

        if (state.animationUiPriorityRaised)
        {
            SetThreadPriority(
                GetCurrentThread(),
                state.animationUiOriginalPriority);
            state.animationUiPriorityRaised = false;
        }
    }

    bool RowVisualMotionActive()
    {
        return state.dragging || !state.rowAnimations.empty();
    }

    void BeginDragPerformance()
    {
        RaiseAnimationUiPriority();
        if (!state.diagnosticsEnabled || state.dragPerformanceActive) return;
        state.dragPerformanceActive = true;
        state.dragPerformanceStartedAt = AnimationTimeSeconds();
        state.dragPerformanceLastFrameAt = 0.0;
        state.dragPerformanceStartFrame = state.fullFrameDrawCount;
        state.dragPerformanceStartBackendDeferrals =
            state.deferredBackendSnapshotCount;
        state.dragPerformanceFrameIntervals.clear();
        state.dragPerformanceFrameIntervals.reserve(256);
        state.dragClockScheduleMilliseconds.Clear();
        state.dragClockWaitMilliseconds.Clear();
        state.dragDispatchMilliseconds.Clear();
        state.dragRenderCpuMilliseconds.Clear();
        state.dragEndDrawMilliseconds.Clear();
        state.dragPresentMilliseconds.Clear();
        state.dragPointerMessageIntervals.Clear();
        state.dragPointerAgeMilliseconds.Clear();
        state.dragCursorDeltaDip.Clear();
        state.dragLastPointerMessageAt = AnimationTimeSeconds();
        state.dragLastPointerPosition = state.pointer;
        state.dragLastPointerPositionValid = true;
    }

    void RecordDragPointerMessage(D2D1_POINT_2F point)
    {
        if (!state.dragPerformanceActive) return;
        const bool changed = !state.dragLastPointerPositionValid
            || std::abs(point.x - state.dragLastPointerPosition.x) > 0.01f
            || std::abs(point.y - state.dragLastPointerPosition.y) > 0.01f;
        if (!changed) return;
        const double now = AnimationTimeSeconds();
        if (state.dragLastPointerMessageAt > 0.0)
        {
            state.dragPointerMessageIntervals.Add(
                (now - state.dragLastPointerMessageAt) * 1000.0);
        }
        state.dragLastPointerMessageAt = now;
        state.dragLastPointerPosition = point;
        state.dragLastPointerPositionValid = true;
    }

    void RecordDragPerformanceFrame()
    {
        if (!state.dragPerformanceActive) return;
        const double now = AnimationTimeSeconds();
        if (state.dragPerformanceLastFrameAt > 0.0)
        {
            state.dragPerformanceFrameIntervals.push_back(
                (now - state.dragPerformanceLastFrameAt) * 1000.0);
        }
        state.dragPerformanceLastFrameAt = now;
    }

    double PerformancePercentile(
        const std::vector<double>& sorted,
        double percentile)
    {
        if (sorted.empty()) return 0.0;
        const double position = std::clamp(percentile, 0.0, 1.0)
            * static_cast<double>(sorted.size() - 1U);
        const std::size_t lower = static_cast<std::size_t>(std::floor(position));
        const std::size_t upper = static_cast<std::size_t>(std::ceil(position));
        const double fraction = position - static_cast<double>(lower);
        return sorted[lower] + (sorted[upper] - sorted[lower]) * fraction;
    }

    std::vector<double> SortedPerformanceSamples(
        const FixedPerformanceSamples& samples)
    {
        std::vector<double> sorted;
        sorted.reserve(samples.count);
        for (std::size_t index = 0; index < samples.count; ++index)
        {
            sorted.push_back(static_cast<double>(samples.values[index]));
        }
        std::sort(sorted.begin(), sorted.end());
        return sorted;
    }

#if defined(KOTLETKA_ENABLE_TEST_HOOKS)
    double MaximumPerformanceSample(
        const FixedPerformanceSamples& samples) noexcept
    {
        double maximum = 0.0;
        for (std::size_t index = 0; index < samples.count; ++index)
        {
            maximum = std::max(
                maximum,
                static_cast<double>(samples.values[index]));
        }
        return maximum;
    }
#endif

    void AddPerformanceMetric(
        kotletka::AuditFields& fields,
        const std::wstring& name,
        const FixedPerformanceSamples& samples)
    {
        const std::vector<double> sorted = SortedPerformanceSamples(samples);
        fields.emplace_back(name + L"_count", std::to_wstring(samples.count));
        fields.emplace_back(name + L"_dropped", std::to_wstring(samples.dropped));
        fields.emplace_back(
            name + L"_p50_ms",
            std::to_wstring(PerformancePercentile(sorted, 0.50)));
        fields.emplace_back(
            name + L"_p95_ms",
            std::to_wstring(PerformancePercentile(sorted, 0.95)));
        fields.emplace_back(
            name + L"_max_ms",
            std::to_wstring(sorted.empty() ? 0.0 : sorted.back()));
    }

    void AddPerformanceDistanceMetric(
        kotletka::AuditFields& fields,
        const std::wstring& name,
        const FixedPerformanceSamples& samples)
    {
        const std::vector<double> sorted = SortedPerformanceSamples(samples);
        fields.emplace_back(name + L"_count", std::to_wstring(samples.count));
        fields.emplace_back(
            name + L"_p95_dip",
            std::to_wstring(PerformancePercentile(sorted, 0.95)));
        fields.emplace_back(
            name + L"_max_dip",
            std::to_wstring(sorted.empty() ? 0.0 : sorted.back()));
    }

    void EndDragPerformance(const wchar_t* reason)
    {
        if (!state.dragPerformanceActive)
        {
            UpdateAnimationUiPriority();
            return;
        }
        const double now = AnimationTimeSeconds();
        const double durationMilliseconds = std::max(
            0.0,
            (now - state.dragPerformanceStartedAt) * 1000.0);
        const std::uint64_t frameCount =
            state.fullFrameDrawCount - state.dragPerformanceStartFrame;
        std::vector<double> sorted = state.dragPerformanceFrameIntervals;
        std::sort(sorted.begin(), sorted.end());
        const double framesPerSecond = durationMilliseconds > 0.0
            ? static_cast<double>(frameCount) * 1000.0 / durationMilliseconds
            : 0.0;
        kotletka::AuditFields fields{
            { L"reason", reason == nullptr ? L"unknown" : reason },
            { L"duration_ms", std::to_wstring(durationMilliseconds) },
            { L"frame_count", std::to_wstring(frameCount) },
            { L"fps", std::to_wstring(framesPerSecond) },
            { L"frame_p50_ms", std::to_wstring(
                PerformancePercentile(sorted, 0.50)) },
            { L"frame_p95_ms", std::to_wstring(
                PerformancePercentile(sorted, 0.95)) },
            { L"frame_max_ms", std::to_wstring(
                sorted.empty() ? 0.0 : sorted.back()) },
            { L"backend_snapshots_deferred", std::to_wstring(
                state.deferredBackendSnapshotCount
                - state.dragPerformanceStartBackendDeferrals) },
            { L"presentation", L"d2d-hwnd+drag-overlay" },
            { L"pipeline_profile", L"qpc-v2" },
            { L"mmcss_active",
                state.animationMmcssHandle != nullptr ? L"1" : L"0" },
            { L"mmcss_high",
                state.animationMmcssPriorityRaised ? L"1" : L"0" },
            { L"mmcss_last_error",
                std::to_wstring(state.animationMmcssLastError) },
            { L"clock_mmcss_active",
                InterlockedCompareExchange(
                    &state.animationClockMmcssActive, 0, 0) != 0
                    ? L"1" : L"0" },
            { L"clock_mmcss_high",
                InterlockedCompareExchange(
                    &state.animationClockMmcssPriorityRaised, 0, 0) != 0
                    ? L"1" : L"0" },
            { L"clock_mmcss_last_error",
                std::to_wstring(InterlockedCompareExchange(
                    &state.animationClockMmcssLastError, 0, 0)) },
        };
        AddPerformanceMetric(
            fields,
            L"clock_schedule",
            state.dragClockScheduleMilliseconds);
        AddPerformanceMetric(fields, L"clock_wait", state.dragClockWaitMilliseconds);
        AddPerformanceMetric(fields, L"dispatch", state.dragDispatchMilliseconds);
        AddPerformanceMetric(fields, L"render_cpu", state.dragRenderCpuMilliseconds);
        AddPerformanceMetric(fields, L"end_draw", state.dragEndDrawMilliseconds);
        AddPerformanceMetric(fields, L"present", state.dragPresentMilliseconds);
        AddPerformanceMetric(
            fields,
            L"pointer_interval",
            state.dragPointerMessageIntervals);
        AddPerformanceMetric(fields, L"pointer_age", state.dragPointerAgeMilliseconds);
        AddPerformanceDistanceMetric(fields, L"cursor_delta", state.dragCursorDeltaDip);
        Audit(L"ui.row_drag.performance", fields);
        state.dragPerformanceActive = false;
        // Keep the completed frame intervals until the next drag begins so a
        // diagnostic client can inspect the exact run after button release.
        // BeginDragPerformance clears every sample set before a new run.
        state.dragLastPointerMessageAt = 0.0;
        state.dragLastPointerPositionValid = false;
        UpdateAnimationUiPriority();
    }

    bool IsPending(
        const std::wstring& deviceKey,
        std::initializer_list<const wchar_t*> operations)
    {
        return std::any_of(
            state.pending.actions.begin(),
            state.pending.actions.end(),
            [&](const PendingAction& action)
            {
                if (!deviceKey.empty() && action.deviceKey != deviceKey)
                {
                    return false;
                }
                return std::any_of(
                    operations.begin(),
                    operations.end(),
                    [&](const wchar_t* operation)
                    {
                        return action.operation == operation;
                    });
            });
    }

    std::vector<PendingAction>::iterator FindPendingAction(
        const std::wstring& requestId,
        const std::wstring& operation)
    {
        return std::find_if(
            state.pending.actions.begin(),
            state.pending.actions.end(),
            [&](const PendingAction& action)
            {
                return !requestId.empty()
                    ? action.requestId == requestId
                    : action.operation == operation;
            });
    }

    bool OperationHoldsPresentation(const std::wstring& operation);

    void CapturePendingPresentation(PendingAction& pending)
    {
        pending.visualBefore.clear();
        if (OperationHoldsPresentation(pending.operation))
        {
            pending.visualBefore = state.presentation.dongles;
        }
        pending.syncAggregateBefore = state.presentation.syncAggregate;
    }

    void RemovePending(const std::wstring& requestId, const std::wstring& operation)
    {
        const auto found = FindPendingAction(requestId, operation);
        if (found != state.pending.actions.end())
        {
            BeginCommittedPresentationTransition(*found);
            state.pending.actions.erase(found);
            const bool commandInFlight = std::any_of(
                state.pending.actions.begin(),
                state.pending.actions.end(),
                [](const PendingAction& action) { return action.begun; });
            if (!commandInFlight)
            {
                const auto next = std::find_if(
                    state.pending.actions.begin(),
                    state.pending.actions.end(),
                    [](const PendingAction& action) { return !action.begun; });
                if (next != state.pending.actions.end()
                    && next->eligibleAtMilliseconds == 0)
                {
                    // This command was queued behind another mutation. Its
                    // presentation starts from the predecessor's committed
                    // state, not from the stale state visible at click time.
                    CapturePendingPresentation(*next);
                    next->eligibleAtMilliseconds = GetTickCount64();
                }
            }
            UpdateSpinnerTimer();
        }
    }

    std::wstring PendingDeviceKey(
        const std::wstring& requestId,
        const std::wstring& operation)
    {
        const auto found = FindPendingAction(requestId, operation);
        return found == state.pending.actions.end() ? L"" : found->deviceKey;
    }

    bool OperationHoldsPresentation(const std::wstring& operation)
    {
        return operation == L"UNPAIR"
            || operation == L"UNPAIR_ALL"
            || operation == L"SYNC_ON"
            || operation == L"SYNC_OFF"
            || operation == L"APPLY_OPTIMIZATION"
            || operation == L"OPTIMIZE_SELECTED"
            || operation == L"RESET_SELECTED";
    }

    std::wstring RoleNeutralDeviceKey(const std::wstring& key)
    {
        for (const std::wstring_view suffix : {
                 std::wstring_view(L"-CAT"),
                  std::wstring_view(L"-DYX") })
        {
            if (key.size() >= suffix.size()
                && std::wstring_view(key).substr(
                    key.size() - suffix.size()) == suffix)
            {
                return key.substr(0, key.size() - suffix.size());
            }
        }
        return key;
    }

    bool SamePresentationDeviceKey(
        const std::wstring& first,
        const std::wstring& second)
    {
        return first == second
            || RoleNeutralDeviceKey(first) == RoleNeutralDeviceKey(second);
    }

    const Dongle* FindCapturedDongle(
        const std::vector<Dongle>& captured,
        const std::wstring& key)
    {
        const auto found = std::find_if(
            captured.begin(),
            captured.end(),
            [&](const Dongle& dongle)
            {
                return SamePresentationDeviceKey(DongleKey(dongle), key);
            });
        return found == captured.end() ? nullptr : &*found;
    }

    void PreserveLiveMotion(const Dongle& live, Dongle& presented)
    {
        presented.motionInterpolationStartIntensity =
            live.motionInterpolationStartIntensity;
        presented.motionTargetIntensity = live.motionTargetIntensity;
        presented.motionVisibleIntensity = live.motionVisibleIntensity;
        presented.motionInterpolationStartedAt = live.motionInterpolationStartedAt;
    }

    const Dongle& PresentedDongle(const Dongle& live, Dongle& storage)
    {
        const bool commandMayOverride = std::any_of(
            state.pending.actions.begin(),
            state.pending.actions.end(),
            [](const PendingAction& action)
            {
                return OperationHoldsPresentation(action.operation);
            });
        if (!commandMayOverride)
        {
            return live;
        }
        const std::wstring key = DongleKey(live);
        bool copied = false;
        const auto ensureCopy = [&]() -> Dongle&
        {
            if (!copied)
            {
                storage = live;
                copied = true;
            }
            return storage;
        };

        // Commands are serialized by the backend. The first matching pending
        // mutation therefore owns the presentation until its terminal event.
        for (const PendingAction& action : state.pending.actions)
        {
            if (!OperationHoldsPresentation(action.operation)) continue;
            if (!action.deviceKey.empty()
                && !SamePresentationDeviceKey(action.deviceKey, key))
            {
                continue;
            }
            const Dongle* before = FindCapturedDongle(action.visualBefore, key);
            if (before == nullptr) continue;

            if (action.operation == L"UNPAIR"
                || action.operation == L"UNPAIR_ALL")
            {
                storage = *before;
                copied = true;
                PreserveLiveMotion(live, storage);
                break;
            }

            if (action.operation == L"SYNC_ON"
                || action.operation == L"SYNC_OFF")
            {
                Dongle& result = ensureCopy();
                result.sync = before->sync;

                break;
            }
            if (action.operation == L"APPLY_OPTIMIZATION"
                || action.operation == L"OPTIMIZE_SELECTED"
                || action.operation == L"RESET_SELECTED")
            {
                Dongle& result = ensureCopy();
                result.id = before->id;
                result.sync = before->sync;
                for (std::size_t index = 0; index < result.channels.size(); ++index)
                {
                    result.channels[index].frequency =
                        before->channels[index].frequency;
                }

                break;
            }
        }

        return copied ? storage : live;
    }

    SyncAggregate PresentedSyncAggregate()
    {
        for (const PendingAction& action : state.pending.actions)
        {
            if (OperationHoldsPresentation(action.operation))
            {
                return action.syncAggregateBefore;
            }
        }
        return state.presentation.syncAggregate;
    }

    void AuditPendingTerminal(
        const std::wstring& requestId,
        const std::wstring& operation,
        const wchar_t* outcome)
    {
        const auto pending = FindPendingAction(requestId, operation);
        if (pending == state.pending.actions.end()) return;
        const std::uint64_t now = GetTickCount64();
        Audit(
            L"backend.command.terminal",
            {
                { L"command", pending->operation },
                { L"request_id", pending->requestId },
                { L"device_uid", pending->deviceKey },
                { L"outcome", outcome == nullptr ? L"unknown" : outcome },
                { L"queue_to_terminal_ms", std::to_wstring(
                    now - pending->queuedAtMilliseconds) },
                { L"begin_to_terminal_ms", std::to_wstring(
                    pending->begunAtMilliseconds == 0
                        ? 0
                        : now - pending->begunAtMilliseconds) },
            });
    }

    std::wstring NormalizeBackendMessage(const std::wstring& source)
    {
        std::wstring normalized;
        normalized.reserve(source.size());
        bool previousWhitespace = true;
        for (wchar_t character : source)
        {
            const bool whitespace = std::iswspace(character) != 0;
            if (whitespace)
            {
                if (!previousWhitespace) normalized.push_back(L' ');
            }
            else
            {
                normalized.push_back(character);
            }
            previousWhitespace = whitespace;
        }
        while (!normalized.empty() && normalized.back() == L' ')
        {
            normalized.pop_back();
        }
        for (const std::wstring prefix : {
                 std::wstring(L"ValueError: "),
                 std::wstring(L"RuntimeError: "),
                 std::wstring(L"Exception: ") })
        {
            if (normalized.rfind(prefix, 0) == 0)
            {
                normalized.erase(0, prefix.size());
                break;
            }
        }
        return normalized.empty()
            ? L"Unknown coordinator error"
            : normalized;
    }

    void ClearBackendError(const std::wstring& reason = L"resolved")
    {
        const bool wasVisible = state.backendError;
        const std::wstring operation = state.backendErrorOperation;
        const std::wstring requestId = state.backendErrorRequestId;
        const std::wstring deviceKey = state.backendErrorDeviceKey;
        state.backendError = false;
        state.backendMessage.clear();
        state.backendErrorOperation.clear();
        state.backendErrorRequestId.clear();
        state.backendErrorDeviceKey.clear();
        state.backendNoticeTextLayout.Reset();
        state.backendNoticeTextLayoutWidth = 0.0f;
        if (wasVisible)
        {
            Audit(
                L"ui.error.dismissed",
                {
                    { L"reason", reason },
                    { L"operation", operation },
                    { L"request_id", requestId },
                    { L"device_uid", deviceKey },
                });
            if (state.window != nullptr)
            {
                InvalidateRect(state.window, nullptr, FALSE);
            }
        }
    }

    void SetBackendError(
        const std::wstring& operation,
        const std::wstring& requestId,
        const std::wstring& deviceKey,
        const std::wstring& message)
    {
        std::wstring normalized = NormalizeBackendMessage(message);
        if (!deviceKey.empty())
        {
            const auto found = std::find_if(
                state.presentation.dongles.begin(),
                state.presentation.dongles.end(),
                [&deviceKey](const Dongle& dongle)
                {
                    return DongleKey(dongle) == deviceKey;
                });
            if (found != state.presentation.dongles.end()
                && !found->id.empty()
                && normalized.rfind(found->id + L": ", 0) != 0)
            {
                normalized = found->id + L": " + normalized;
            }
        }
        const bool duplicate = state.backendError
            && state.backendErrorOperation == operation
            && state.backendErrorDeviceKey == deviceKey
            && state.backendMessage == normalized;
        if (duplicate)
        {
            // Repeated delivery of the same backend failure must not keep an
            // otherwise transient notification alive forever.
            Audit(
                L"ui.error.duplicate_ignored",
                {
                    { L"operation", operation },
                    { L"request_id", requestId },
                    { L"device_uid", deviceKey },
                });
            return;
        }
        state.backendError = true;
        state.backendMessage = normalized;
        state.backendErrorOperation = operation;
        state.backendErrorRequestId = requestId;
        state.backendErrorDeviceKey = deviceKey;
        state.backendNoticeTextLayout.Reset();
        state.backendNoticeTextLayoutWidth = 0.0f;
        if (state.window != nullptr)
        {
            // Visible notices are reserved for failures that leave the
            // coordinator unusable.  Keep that explanation on screen until
            // recovery or an explicit dismissal instead of silently hiding
            // it while every affected control remains disabled.
            InvalidateRect(state.window, nullptr, FALSE);
        }
        Audit(
            L"ui.error.shown",
            {
                { L"operation", operation },
                { L"request_id", requestId },
                { L"device_uid", deviceKey },
                { L"message", normalized },
            });
    }

    void SuppressBackendError(
        const std::wstring& operation,
        const std::wstring& requestId,
        const std::wstring& deviceKey,
        const std::wstring& errorCode,
        const std::wstring& message,
        const std::wstring& reason)
    {
        // Recoverable radio/HID failures remain fully available in diagnostic
        // logs, but do not interrupt the user with a notice that disappears as
        // soon as the next snapshot or automatic restart succeeds.
        Audit(
            L"ui.error.suppressed",
            {
                { L"operation", operation },
                { L"request_id", requestId },
                { L"device_uid", deviceKey },
                { L"error_code", errorCode },
                { L"message", NormalizeBackendMessage(message) },
                { L"reason", reason },
            });
    }

    bool ReserveAutomaticMonitorRestart()
    {
        const std::uint64_t now = GetTickCount64();
        while (!state.monitorRestartTicks.empty()
            && now - state.monitorRestartTicks.front()
                >= MonitorRestartWindowMilliseconds)
        {
            state.monitorRestartTicks.pop_front();
        }
        if (state.monitorRestartTicks.size()
            >= MaximumMonitorRestartsPerWindow)
        {
            return false;
        }
        state.monitorRestartTicks.push_back(now);
        return true;
    }

    bool SameBackendActionScope(
        const std::wstring& leftRequestId,
        const std::wstring& leftOperation,
        const std::wstring& leftDeviceKey,
        const std::wstring& rightRequestId,
        const std::wstring& rightOperation,
        const std::wstring& rightDeviceKey)
    {
        const bool sameRequest = !leftRequestId.empty()
            && leftRequestId == rightRequestId;
        const bool sameOperationAndDevice = leftOperation == rightOperation
            && leftDeviceKey == rightDeviceKey;
        return sameRequest || sameOperationAndDevice;
    }

    std::uint64_t PendingTerminalTimeoutMilliseconds(
        const std::wstring& operation)
    {
        if (operation == L"OPTIMIZE_SELECTED" || operation == L"RESET_SELECTED") return 1'800'000;
        if (operation == L"PREVIEW_OPTIMIZATION") return 120'000;
        if (operation == L"APPLY_OPTIMIZATION")
        {
            return 600'000;
        }
        // Every written CAT reboots, is read back and must reach LOCK again.
        if (operation == L"APPLY_HOP_PLAN") return 600'000;
        if (operation == L"SYNC_ON" || operation == L"SYNC_OFF")
        {
            return 300'000;
        }
        if (operation == L"UNPAIR")
        {
            return 180'000;
        }
        return 120'000;
    }

    void CloseRadioDialog(const std::wstring& failure = {});

    void CheckPendingActionWatchdog()
    {
        if (state.pending.actions.empty()) return;
        const std::uint64_t now = GetTickCount64();
        auto expired = state.pending.actions.end();
        bool beginTimeout = false;
        for (auto candidate = state.pending.actions.begin();
             candidate != state.pending.actions.end();
             ++candidate)
        {
            if (candidate->begun)
            {
                const std::uint64_t started = candidate->begunAtMilliseconds;
                if (started != 0
                    && now - started >= PendingTerminalTimeoutMilliseconds(
                        candidate->operation))
                {
                    expired = candidate;
                    break;
                }
                continue;
            }
            // Backend executes commands serially. Only the head request is
            // eligible for a BEGIN timeout; later requests legitimately wait
            // behind the active command and must not fail while queued.
            if (candidate->eligibleAtMilliseconds != 0
                && now - candidate->eligibleAtMilliseconds
                    >= PendingBeginTimeoutMilliseconds)
            {
                expired = candidate;
                beginTimeout = true;
            }
            break;
        }
        if (expired == state.pending.actions.end()) return;

        const PendingAction action = *expired;
        if (state.radioDialog.busy)
        {
            CloseRadioDialog(L"The operation timed out. Check the selected CATs.");
        }
        const std::size_t abandonedCount = state.pending.actions.size();
        SetBackendReady(false);
        state.pending.pairAllActive = false;
        state.pending.optimizationWorkflowActive = false;
        state.pending.hopPlanWorkflowActive = false;
        state.pending.pairingAwaitingSnapshot.clear();

        state.pending.actions.clear();
        UpdateSpinnerTimer();

        // A timed-out mutation may still be running. Merely unlocking its
        // button would allow a duplicate write to enter the same HID lane.
        // Retire the wedged process, discard every command that was queued
        // behind it, then let a fresh backend rediscover authoritative state.
        state.backend.Stop();
        const bool restarted = !state.backendWorkspace.empty()
            && state.backend.Start(
                state.window,
                state.backendWorkspace,
                AllowDevelopmentBackend(),
                state.diagnosticsEnabled);
        const std::wstring message = std::wstring(beginTimeout
            ? L"The backend did not start the command within 30 seconds"
            : L"The backend did not finish the command within the safe time limit")
            + (restarted
                ? L". The backend was restarted and the devices are being read again"
                : L". The backend was stopped; restart the coordinator");
        if (restarted)
        {
            SuppressBackendError(
                action.operation,
                action.requestId,
                action.deviceKey,
                L"COMMAND_WATCHDOG_RECOVERED",
                message,
                L"backend_restarted");
        }
        else
        {
            SetBackendError(
                action.operation,
                action.requestId,
                action.deviceKey,
                message);
        }
        Audit(
            L"backend.command.watchdog_timeout",
            {
                { L"command", action.operation },
                { L"request_id", action.requestId },
                { L"device_uid", action.deviceKey },
                { L"stage", beginTimeout ? L"begin" : L"terminal" },
                { L"backend_restarted", restarted ? L"1" : L"0" },
                { L"abandoned_count", std::to_wstring(abandonedCount) },
                { L"queued_ms", std::to_wstring(
                    now - action.queuedAtMilliseconds) },
            });
    }

    std::wstring RowActionCommand(const Dongle& dongle)
    {
        return dongle.trackerConnected ? L"UNPAIR" : L"PAIR";
    }

    std::wstring RowActionLabel(const Dongle& dongle)
    {
        return dongle.trackerConnected ? L"Unpair" : L"Pair";
    }

    bool OptimizePending()
    {
        return IsPending(L"", {L"OPTIMIZE_SELECTED"}) || state.pending.optimizationWorkflowActive || IsPending(
            L"",
            {
                L"PREVIEW_OPTIMIZATION",
                L"APPLY_OPTIMIZATION",
                L"DISCARD_OPTIMIZATION"
            });
    }

    bool HopPlanPending()
    {
        return state.pending.hopPlanWorkflowActive || IsPending(
            L"",
            {
                L"PREVIEW_HOP_PLAN",
                L"APPLY_HOP_PLAN",
                L"DISCARD_HOP_PLAN"
            });
    }

    bool HopPlanButtonPrimary()
    {
        // The filled style marks work to do: some CAT stores an anchor other
        // than the one the planner recommends for the current table.
        return std::any_of(
            state.presentation.dongles.begin(),
            state.presentation.dongles.end(),
            [](const Dongle& dongle)
            {
                return dongle.role == Role::Cat
                    && dongle.hopState == L"STALE";
            });
    }

    bool SyncPending()
    {
        return IsPending(L"", { L"SYNC_ON", L"SYNC_OFF" });
    }

    bool SyncButtonPrimary()
    {
        return PresentedSyncAggregate() != SyncAggregate::Locked;
    }

    std::wstring SyncButtonLabel()
    {
        switch (PresentedSyncAggregate())
        {
        case SyncAggregate::Locked:
            return L"Disable SYNC";
        case SyncAggregate::Mixed:
        case SyncAggregate::Fault:
        default:
            return L"Enable SYNC";
        }
    }

    bool PairAllPending()
    {
        return IsPending(L"", { L"PAIR_ALL" });
    }

    bool PairAllBusy()
    {
        return state.pending.pairAllActive || PairAllPending();
    }

    bool UnpairAllPending()
    {
        return IsPending(L"", { L"UNPAIR_ALL" });
    }

    bool RowActionPending(const Dongle& dongle)
    {
        return IsPending(
            DongleKey(dongle),
            { L"PAIR", L"UNPAIR" });
    }

    float TrackerValueTransitionProgress(const Dongle& dongle)
    {
        if (!dongle.trackerTransitionAnimating) return 1.0f;
        return std::clamp(
            static_cast<float>(
                (AnimationTimeSeconds() - dongle.trackerTransitionStartedAt)
                / TrackerValueAnimationDurationSeconds),
            0.0f,
            1.0f);
    }

    bool TrackerValueAnimationActive(const Dongle& dongle)
    {
        return dongle.trackerTransitionAnimating
            && TrackerValueTransitionProgress(dongle) < 1.0f;
    }

    bool TrackerConnectionAnimationActive(const Dongle& dongle)
    {
        return TrackerValueAnimationActive(dongle)
            && dongle.previousTracker.empty() != dongle.tracker.empty();
    }

    float ChannelValueTransitionProgress(const Channel& channel)
    {
        if (!channel.valueTransitionAnimating) return 1.0f;
        return std::clamp(
            static_cast<float>(
                (AnimationTimeSeconds() - channel.valueTransitionStartedAt)
                / ChannelValueAnimationDurationSeconds),
            0.0f,
            1.0f);
    }

    bool ChannelValueAnimationActive(const Channel& channel)
    {
        return channel.valueTransitionAnimating
            && ChannelValueTransitionProgress(channel) < 1.0f;
    }

    float SyncValueTransitionProgress(const Dongle& dongle)
    {
        if (!dongle.syncTransitionAnimating) return 1.0f;
        return std::clamp(
            static_cast<float>(
                (AnimationTimeSeconds() - dongle.syncTransitionStartedAt)
                / SyncValueAnimationDurationSeconds),
            0.0f,
            1.0f);
    }

    bool SyncValueAnimationActive(const Dongle& dongle)
    {
        return dongle.syncTransitionAnimating
            && SyncValueTransitionProgress(dongle) < 1.0f;
    }

    StatusVisual CurrentStatusVisual(const Dongle& dongle)
    {
        return { dongle.role, dongle.inactive };
    }

    bool SameStatusVisual(const StatusVisual& first, const StatusVisual& second)
    {
        return first.role == second.role && first.inactive == second.inactive;
    }

    float StatusValueTransitionProgress(const Dongle& dongle)
    {
        if (!dongle.statusTransitionAnimating) return 1.0f;
        return std::clamp(
            static_cast<float>(
                (AnimationTimeSeconds() - dongle.statusTransitionStartedAt)
                / StatusValueAnimationDurationSeconds),
            0.0f,
            1.0f);
    }

    bool StatusValueAnimationActive(const Dongle& dongle)
    {
        return dongle.statusTransitionAnimating
            && StatusValueTransitionProgress(dongle) < 1.0f;
    }

    bool LiveValueAnimationsActive()
    {
        return std::any_of(
            state.presentation.dongles.begin(),
            state.presentation.dongles.end(),
            [](const Dongle& dongle)
            {
                if (TrackerValueAnimationActive(dongle)
                    || SyncValueAnimationActive(dongle)
                    || StatusValueAnimationActive(dongle))
                {
                    return true;
                }
                return std::any_of(
                    dongle.channels.begin(),
                    dongle.channels.end(),
                    [](const Channel& channel)
                    {
                        return ChannelValueAnimationActive(channel);
                    });
            });
    }

    bool RowActionBusy(const Dongle& dongle)
    {
        if (dongle.pairing
            || state.pending.pairingAwaitingSnapshot.find(
                DongleKey(dongle))
                != state.pending.pairingAwaitingSnapshot.end()
            || RowActionPending(dongle))
        {
            return true;
        }
        if (UnpairAllPending()) return true;
        // Keep the operation affordance in its animated busy state while the
        // connection changes between bound and unbound. This lets the spinner
        // fade into the new label instead of replacing "Unpair" with
        // "Pair" in a single frame.
        if (TrackerConnectionAnimationActive(dongle)
            && dongle.trackerTransitionHoldsActionBusy)
        {
            return true;
        }
        return !dongle.trackerConnected && PairAllBusy();
    }

    bool AnyPairingInProgress()
    {
        return !state.pending.pairingAwaitingSnapshot.empty()
            || std::any_of(
                state.presentation.dongles.begin(),
                state.presentation.dongles.end(),
                [](const Dongle& dongle) { return dongle.pairing; });
    }

    void BeginCommittedPresentationTransition(const PendingAction& action)
    {
        if (!OperationHoldsPresentation(action.operation)
            || action.visualBefore.empty())
        {
            return;
        }
        const double now = AnimationTimeSeconds();
        for (Dongle& live : state.presentation.dongles)
        {
            const std::wstring key = DongleKey(live);
            if (!action.deviceKey.empty()
                && !SamePresentationDeviceKey(action.deviceKey, key))
            {
                continue;
            }
            const Dongle* before = FindCapturedDongle(
                action.visualBefore,
                key);
            if (before == nullptr) continue;

            const bool fullReceiverCommit = action.operation == L"UNPAIR"
                || action.operation == L"UNPAIR_ALL";
            const bool syncCommit = fullReceiverCommit
                || action.operation == L"SYNC_ON"
                || action.operation == L"SYNC_OFF"
                || action.operation == L"APPLY_OPTIMIZATION";
            const bool channelCommit = fullReceiverCommit
                || action.operation == L"APPLY_OPTIMIZATION";
            const bool statusCommit = fullReceiverCommit
                || action.operation == L"SYNC_ON"
                || action.operation == L"SYNC_OFF"
                || action.operation == L"APPLY_OPTIMIZATION";

            if (fullReceiverCommit && before->tracker != live.tracker)
            {
                live.previousTracker = before->tracker;
                live.trackerTransitionStartedAt = now;
                live.trackerTransitionAnimating = true;
                // The command's spinner is already fading directly into its
                // final label. Tracker/RSSI values animate concurrently and
                // must not add another 160+140 ms busy phase afterwards.
                live.trackerTransitionHoldsActionBusy = false;
            }
            if (syncCommit && before->sync != live.sync)
            {
                live.previousSync = before->sync;
                live.syncTransitionStartedAt = now;
                live.syncTransitionAnimating = true;
            }
            if (channelCommit)
            {
                for (std::size_t index = 0;
                    index < live.channels.size();
                    ++index)
                {
                    Channel& current = live.channels[index];
                    const Channel& previous = before->channels[index];
                    if (current.frequency == previous.frequency
                        && current.hasRssi == previous.hasRssi)
                    {
                        continue;
                    }
                    current.previousFrequency = previous.frequency;
                    current.previousRssi = previous.rssi;
                    current.previousHasRssi = previous.hasRssi;
                    current.valueTransitionStartedAt = now;
                    current.valueTransitionAnimating = true;
                }
            }
            if (statusCommit)
            {
                const StatusVisual previous = CurrentStatusVisual(*before);
                const StatusVisual current = CurrentStatusVisual(live);
                if (!SameStatusVisual(previous, current))
                {
                    live.previousStatus = previous;
                    live.statusTransitionStartedAt = now;
                    live.statusTransitionAnimating = true;
                }
            }
        }
    }

    bool ButtonBusyAnimationsActive()
    {
        return std::any_of(
            state.buttonBusyAnimations.begin(),
            state.buttonBusyAnimations.end(),
            [](const auto& item)
            {
                const ButtonBusyAnimation& animation = item.second;
                return animation.animating
                    || animation.value > ButtonBusyAnimationEpsilon;
            });
    }

    bool SpinnerRequired()
    {
        return !state.pending.actions.empty()
            || state.radioDialog.busy
            || state.pending.optimizationWorkflowActive
            || state.pending.hopPlanWorkflowActive
            || state.pending.pairAllActive
            || AnyPairingInProgress()
            || LiveValueAnimationsActive()
            || ButtonBusyAnimationsActive()
            || (!PreviewMode()
                && !state.backendReady
                && state.backendUnavailableStartedAt > 0.0
                && AnimationTimeSeconds()
                    - state.backendUnavailableStartedAt
                    < BackendUnavailableVisualDelaySeconds);
    }

    void UpdateSpinnerTimer()
    {
        const bool required = SpinnerRequired();
        if (required && !state.spinnerTimerRunning)
        {
            if (SetTimer(
                    state.window,
                    SpinnerTimerId,
                    SpinnerIntervalMilliseconds,
                    nullptr) != 0)
            {
                state.spinnerTimerRunning = true;
            }
        }
        else if (!required && state.spinnerTimerRunning)
        {
            KillTimer(state.window, SpinnerTimerId);
            state.spinnerTimerRunning = false;
        }
    }

    void SetBackendReady(bool ready)
    {
        if (state.backendReady == ready) return;
        state.backendReady = ready;
        state.backendUnavailableStartedAt = ready
            ? 0.0
            : AnimationTimeSeconds();
        UpdateSpinnerTimer();
    }

    bool BackendPayloadAllowed(const wchar_t* record)
    {
        if (PreviewMode() || state.backendReady) return true;
        Audit(
            L"backend.payload.discarded",
            {
                { L"record", record == nullptr ? L"" : record },
                { L"reason", L"compatible_ready_not_received" },
            });
        return false;
    }

    bool BeginBackendSession(const std::wstring& sessionId)
    {
        if (sessionId.empty()
            || sessionId == state.authoritative.backendSessionId)
        {
            return false;
        }
        state.authoritative.backendSessionId = sessionId;
        state.authoritative.snapshotGeneration = 0;
        state.authoritative.completeSnapshotReceived = false;
        state.authoritative.preservePresentationUntilComplete =
            !state.presentation.dongles.empty();
        state.authoritative.snapshot = {};
        // Preserve the last stable presentation until the new process sends
        // its first snapshot. Generation ordering then restarts inside the
        // explicitly identified backend session.
        state.authoritative.syncAggregate =
            state.presentation.syncAggregate;
        // Request ids and pending lifecycle markers belong to one backend
        // process. They must never survive into a new session and correlate
        // with unrelated commands which restart numbering from one.
        state.pending.actions.clear();
        state.pending.optimizationWorkflowActive = false;
        state.pending.hopPlanWorkflowActive = false;
        state.pending.pairAllActive = false;
        state.pending.pairingAwaitingSnapshot.clear();

        state.deferredBackendSnapshot = {};
        state.hasDeferredBackendSnapshot = false;
        UpdateSpinnerTimer();
        return true;
    }

    bool BackendControlsUnavailable()
    {
        return !PreviewMode()
            && (!state.backend.Running() || !state.backendReady);
    }

    bool BackendControlsVisuallyUnavailable()
    {
        if (!BackendControlsUnavailable()) return false;
        if (state.backendError
            || state.backendUnavailableStartedAt <= 0.0)
        {
            return true;
        }
        return AnimationTimeSeconds() - state.backendUnavailableStartedAt
            >= BackendUnavailableVisualDelaySeconds;
    }

    bool ActionBlocked(const HitResult& hit)
    {
        if (hit.control == Control::RadioCancel) return state.radioDialog.busy;
        if (hit.control == Control::RadioBackdrop) return true;
        if (hit.control == Control::RadioSelectAll || hit.control == Control::RadioItem)
        {
            return state.radioDialog.busy || state.radioDialog.done
                || (hit.control == Control::RadioItem
                    && (hit.row < 0 || hit.row >= static_cast<int>(state.radioDialog.entries.size())
                        || !state.radioDialog.entries[static_cast<std::size_t>(hit.row)].enabled));
        }
        if (hit.control == Control::RadioSubmit)
        {
            if (state.radioDialog.done) return false;
            return state.radioDialog.busy
                || BackendControlsUnavailable() || AnyPairingInProgress()
                || std::none_of(state.radioDialog.entries.begin(), state.radioDialog.entries.end(),
                    [](const RadioDialogEntry& row) { return row.enabled && row.selected; });
        }
        if (BackendControlsUnavailable())
        {
            return true;
        }
        switch (hit.control)
        {
        case Control::Optimize:
        case Control::Reset:
            return OptimizePending() || IsPending(L"", {L"OPTIMIZE_SELECTED", L"RESET_SELECTED"})
                || !state.pending.actions.empty() || AnyPairingInProgress();
        case Control::Sync:
            return SyncPending() || AnyPairingInProgress();
        case Control::HopPlan:
            return HopPlanPending()
                || OptimizePending()
                || SyncPending()
                || AnyPairingInProgress();
        case Control::BindAll:
            return PairAllBusy();
        case Control::UnbindAll:
            return UnpairAllPending();
        case Control::RowAction:
            if (hit.row >= 0
                && hit.row < static_cast<int>(state.presentation.dongles.size()))
            {
                return RowActionBusy(
                    state.presentation.dongles[static_cast<std::size_t>(hit.row)]);
            }
            return true;
        default:
            return false;
        }
    }

    D2D1_COLOR_F Color(std::uint32_t rgb, float alpha = 1.0f)
    {
        return D2D1::ColorF(rgb, alpha);
    }

    int ScaleLogical(int value, UINT dpi)
    {
        return MulDiv(value, static_cast<int>(dpi), 96);
    }

    struct TableVerticalMetrics
    {
        int contentTop{};
        int tableTop{};
        int bodyTop{};
        int rowHeight{};
        int pageInset{};
    };

    TableVerticalMetrics TableVerticalPixels(UINT dpi, bool topBorder = true)
    {
        // Use the same physical-pixel rounding for layout and window sizing.
        // In particular, a 34-DIP caption is 42.5 px at 125% scale.
        TableVerticalMetrics result;
        result.pageInset = ScaleLogical(LogicalPageInset, dpi);
        result.contentTop = (topBorder ? 1 : 0)
            + ScaleLogical(static_cast<int>(LogicalTitleBarHeight) + LogicalPageInset, dpi);
        result.tableTop = result.contentTop
            + ScaleLogical(LogicalToolbarHeight + LogicalPageInset, dpi);
        result.bodyTop = result.tableTop + ScaleLogical(LogicalTableHeaderHeight, dpi);
        result.rowHeight = ScaleLogical(LogicalTableRowHeight, dpi);
        return result;
    }

    int ClientHeightForRows(int rows, UINT dpi)
    {
        const TableVerticalMetrics vertical = TableVerticalPixels(dpi);
        // TableBodyViewport excludes the table's final physical border pixel.
        return vertical.bodyTop + rows * vertical.rowHeight + 1 + vertical.pageInset;
    }

    int WindowHeightForRows(int rows, UINT dpi)
    {
        // WM_NCCALCSIZE extends client content through the entire top frame,
        // while retaining the normal bottom resize frame. Count only that
        // non-client bottom here, not a second system caption/top border.
        RECT frame{};
        if (AdjustWindowRectExForDpi(&frame, NativeWindowStyle & ~WS_CAPTION,
                FALSE, 0, dpi))
        {
            return ClientHeightForRows(rows, dpi) + frame.bottom;
        }
        // Preserve a usable window if Windows cannot provide themed metrics.
        return ClientHeightForRows(rows, dpi)
            + GetSystemMetricsForDpi(SM_CYSIZEFRAME, dpi)
            + GetSystemMetricsForDpi(SM_CXPADDEDBORDER, dpi);
    }

    // Where a window of this frame goes for so many dongles. On opening it is
    // centred in the work area; later it only grows, keeping its top unless
    // the bottom would leave the work area.
    RECT WindowRectangleForRows(const RECT& frame, const RECT& work, int dongles, UINT dpi, bool opening)
    {
        const int rows = std::clamp(dongles, MinimumVisibleRows, InitialVisibleRows);
        const int current = frame.bottom - frame.top;
        const int height = std::max(WindowHeightForRows(MinimumVisibleRows, dpi),
            std::min(WindowHeightForRows(rows, dpi), static_cast<int>(work.bottom - work.top)));
        if (!opening && height <= current) return frame;
        const LONG top = opening
            ? work.top + std::max<LONG>(0, (work.bottom - work.top - height) / 2)
            : std::clamp<LONG>(frame.top, work.top, std::max<LONG>(work.top, work.bottom - height));
        return RECT{ frame.left, top, frame.right, top + height };
    }

    void FitWindowHeightToRows()
    {
        if (!state.windowHeightFollowsRows || !IsWindow(state.window)
            || IsZoomed(state.window) || IsIconic(state.window))
        {
            return;
        }
        RECT frame{};
        MONITORINFO monitor{ sizeof(monitor) };
        if (!GetWindowRect(state.window, &frame)
            || !GetMonitorInfoW(MonitorFromWindow(state.window, MONITOR_DEFAULTTONEAREST), &monitor))
        {
            return;
        }
        const RECT wanted = WindowRectangleForRows(frame, monitor.rcWork,
            static_cast<int>(state.presentation.dongles.size()), state.dpi, state.startupRevealPending);
        if (!EqualRect(&wanted, &frame))
        {
            state.fittingWindowHeight = true;
            SetWindowPos(state.window, nullptr, wanted.left, wanted.top,
                wanted.right - wanted.left, wanted.bottom - wanted.top, SWP_NOZORDER | SWP_NOACTIVATE);
            state.fittingWindowHeight = false;
        }
        state.fittedWindowHeight = wanted.bottom - wanted.top;
    }

    // Any other height of the shown window (the frame, a snap, the system
    // menu) is the user's: from then on the window keeps the size it was given.
    void NoteWindowHeight()
    {
        if (!state.windowHeightFollowsRows || state.fittingWindowHeight || state.startupRevealPending
            || !IsWindowVisible(state.window) || IsZoomed(state.window) || IsIconic(state.window))
        {
            return;
        }
        RECT frame{};
        if (GetWindowRect(state.window, &frame) && frame.bottom - frame.top != state.fittedWindowHeight)
        {
            state.windowHeightFollowsRows = false;
        }
    }

    int ReferenceClientWidthPixels(int logicalOuterWidth, UINT dpi)
    {
        // The Web host uses a regular overlapped window. Its 1024-DIP width
        // includes the invisible resize frame, while our custom non-client
        // frame turns the complete HWND into client content. Subtract the
        // frame that the Web host loses so both render the same content width.
        const int frame = GetSystemMetricsForDpi(SM_CXSIZEFRAME, dpi)
            + GetSystemMetricsForDpi(SM_CXPADDEDBORDER, dpi);
        return std::max(1, ScaleLogical(logicalOuterWidth, dpi) - frame * 2);
    }

    float ToDip(LONG pixels)
    {
        return static_cast<float>(pixels) * 96.0f / static_cast<float>(state.dpi);
    }

    float Width(const D2D1_RECT_F& rectangle)
    {
        return rectangle.right - rectangle.left;
    }

    float Height(const D2D1_RECT_F& rectangle)
    {
        return rectangle.bottom - rectangle.top;
    }

    float CubicBezierComponent(float parameter, float first, float second)
    {
        const float inverse = 1.0f - parameter;
        return 3.0f * inverse * inverse * parameter * first
            + 3.0f * inverse * parameter * parameter * second
            + parameter * parameter * parameter;
    }

    float CubicBezierDerivative(float parameter, float first, float second)
    {
        const float inverse = 1.0f - parameter;
        return 3.0f * inverse * inverse * first
            + 6.0f * inverse * parameter * (second - first)
            + 3.0f * parameter * parameter * (1.0f - second);
    }

    float ReorderEase(float progress)
    {
        // Exact Web reference curve: cubic-bezier(0.22, 1, 0.36, 1).
        progress = std::clamp(progress, 0.0f, 1.0f);
        float parameter = progress;
        for (int iteration = 0; iteration < 6; ++iteration)
        {
            const float error = CubicBezierComponent(parameter, 0.22f, 0.36f) - progress;
            const float derivative = CubicBezierDerivative(parameter, 0.22f, 0.36f);
            if (std::abs(derivative) < 0.0001f) break;
            parameter = std::clamp(parameter - error / derivative, 0.0f, 1.0f);
        }
        return CubicBezierComponent(parameter, 1.0f, 1.0f);
    }

    float ButtonBusyEase(float progress)
    {
        // A symmetric smoothstep keeps both ends still and makes the busy
        // transition feel deliberate without the aggressive acceleration of
        // the row-reorder curve.
        progress = std::clamp(progress, 0.0f, 1.0f);
        return progress * progress * (3.0f - 2.0f * progress);
    }

    std::uint64_t ButtonBusyAnimationKey(Control control, int row)
    {
        return
            (static_cast<std::uint64_t>(
                static_cast<std::uint32_t>(control)) << 32)
            | static_cast<std::uint32_t>(row + 1);
    }

    float ButtonBusyProgress(Control control, int row, bool busy)
    {
        if (control == Control::None) return busy ? 1.0f : 0.0f;

        const double now = AnimationTimeSeconds();
        ButtonBusyAnimation& animation = state.buttonBusyAnimations[
            ButtonBusyAnimationKey(control, row)];
        animation.lastSeenFrame = state.buttonBusyAnimationFrame;

        if (animation.animating)
        {
            const float progress = std::clamp(
                static_cast<float>(
                    (now - animation.startedAt)
                    / ButtonBusyAnimationDurationSeconds),
                0.0f,
                1.0f);
            const float target = animation.targetBusy ? 1.0f : 0.0f;
            animation.value = animation.from
                + (target - animation.from) * ButtonBusyEase(progress);
            if (progress >= 1.0f)
            {
                animation.value = target;
                animation.animating = false;
            }
        }

        if (animation.targetBusy != busy)
        {
            // Begin from the value already visible on screen. Reversing an
            // operation during the 140-ms transition therefore remains
            // continuous instead of jumping to either endpoint.
            animation.from = animation.value;
            animation.targetBusy = busy;
            animation.startedAt = now;
            animation.animating = true;
        }
        return std::clamp(animation.value, 0.0f, 1.0f);
    }

    void PruneButtonBusyAnimations()
    {
        for (auto iterator = state.buttonBusyAnimations.begin();
            iterator != state.buttonBusyAnimations.end();)
        {
            if (iterator->second.lastSeenFrame
                != state.buttonBusyAnimationFrame)
            {
                iterator = state.buttonBusyAnimations.erase(iterator);
            }
            else
            {
                ++iterator;
            }
        }
    }

    float MotionHighlightOpacity(float intensity)
    {
        return std::clamp(intensity, 0.0f, 1.0f)
            * MotionHighlightMaximumOpacity;
    }

    bool DongleMotionInterpolationActive(const Dongle& dongle)
    {
        return std::abs(
            dongle.motionTargetIntensity - dongle.motionVisibleIntensity)
            > MotionIntensityEpsilon;
    }

    void AdvanceDongleMotionInterpolation(Dongle& dongle, double now)
    {
        if (!DongleMotionInterpolationActive(dongle))
        {
            dongle.motionVisibleIntensity = dongle.motionTargetIntensity;
            dongle.motionInterpolationStartIntensity =
                dongle.motionTargetIntensity;
            dongle.motionInterpolationStartedAt = now;
            return;
        }
        if (dongle.motionInterpolationStartedAt <= 0.0)
        {
            dongle.motionVisibleIntensity = dongle.motionTargetIntensity;
            dongle.motionInterpolationStartIntensity =
                dongle.motionTargetIntensity;
            dongle.motionInterpolationStartedAt = now;
            return;
        }

        const float progress = std::clamp(
            static_cast<float>(
                (now - dongle.motionInterpolationStartedAt)
                / MotionInterpolationDurationSeconds),
            0.0f,
            1.0f);
        dongle.motionVisibleIntensity =
            dongle.motionInterpolationStartIntensity
            + (dongle.motionTargetIntensity
                - dongle.motionInterpolationStartIntensity) * progress;
        if (progress >= 1.0f)
        {
            dongle.motionVisibleIntensity = dongle.motionTargetIntensity;
            dongle.motionInterpolationStartIntensity =
                dongle.motionTargetIntensity;
        }
    }

    bool MotionInterpolationsActive()
    {
        return std::any_of(
            state.presentation.dongles.begin(),
            state.presentation.dongles.end(),
            [](const Dongle& dongle)
            {
                return DongleMotionInterpolationActive(dongle);
            });
    }

    bool MotionHighlightsVisible()
    {
        return std::any_of(
            state.presentation.dongles.begin(),
            state.presentation.dongles.end(),
            [](const Dongle& dongle)
            {
                return dongle.motionVisibleIntensity
                    > MotionIntensityEpsilon;
            });
    }

    bool SetDongleMotionTarget(Dongle& dongle, int target, double now)
    {
        AdvanceDongleMotionInterpolation(dongle, now);
        const float normalized = static_cast<float>(
            std::clamp(target, 0, 1000)) / 1000.0f;
        if (std::abs(normalized - dongle.motionTargetIntensity)
            <= MotionIntensityEpsilon)
        {
            return false;
        }
        dongle.motionInterpolationStartIntensity =
            dongle.motionVisibleIntensity;
        dongle.motionTargetIntensity = normalized;
        dongle.motionInterpolationStartedAt = now;
        if (DongleMotionInterpolationActive(dongle))
        {
            ScheduleRowAnimationFrame();
        }
        return true;
    }

    void AdvanceMotionInterpolations(double now)
    {
        for (Dongle& dongle : state.presentation.dongles)
        {
            if (!DongleMotionInterpolationActive(dongle)) continue;
            AdvanceDongleMotionInterpolation(dongle, now);
        }
    }

    void AdvanceThemeAnimation(double now)
    {
        ThemeAnimation& animation = state.themeAnimation;
        if (!animation.animating) return;
        const float elapsed = animation.duration <= 0.0
            ? 1.0f
            : std::clamp(
                static_cast<float>((now - animation.startedAt)
                    / animation.duration),
                0.0f,
                1.0f);
        animation.value = animation.from
            + (animation.target - animation.from) * ReorderEase(elapsed);
        if (elapsed >= 1.0f)
        {
            animation.value = animation.target;
            animation.animating = false;
            ApplyPendingNativeThemeUpdate();
        }
    }

    bool ThemeAnimationActive()
    {
        return state.themeAnimation.animating;
    }

    const std::wstring& VisualDongleKey(const Dongle& dongle)
    {
        return dongle.uid.empty() ? dongle.id : dongle.uid;
    }

    double AdvanceRowAnimationClock(double wallNow)
    {
        if (!state.rowAnimationClockReady || state.rowAnimations.empty())
        {
            state.rowAnimationClockSeconds = wallNow;
            state.rowAnimationWallSeconds = wallNow;
            state.rowAnimationClockReady = true;
            return state.rowAnimationClockSeconds;
        }

        const double elapsed = std::max(
            0.0,
            wallNow - state.rowAnimationWallSeconds);
        state.rowAnimationWallSeconds = wallNow;
        state.rowAnimationClockSeconds += std::min(
            elapsed,
            RowAnimationMaximumFrameStepSeconds);
        return state.rowAnimationClockSeconds;
    }

    float RowAnimationOffset(const Dongle& dongle, double animationNow)
    {
        const std::wstring& key = VisualDongleKey(dongle);
        const auto found = std::find_if(
            state.rowAnimations.begin(), state.rowAnimations.end(),
            [&](const RowAnimation& animation) { return animation.key == key; });
        if (found == state.rowAnimations.end()) return 0.0f;
        const float progress = std::clamp(
            static_cast<float>((animationNow - found->startedAt)
                / RowAnimationDurationSeconds),
            0.0f,
            1.0f);
        return found->startOffset * (1.0f - ReorderEase(progress));
    }

    bool Contains(const D2D1_RECT_F& rectangle, D2D1_POINT_2F point)
    {
        return point.x >= rectangle.left && point.x < rectangle.right
            && point.y >= rectangle.top && point.y < rectangle.bottom;
    }

    Channel Rssi(const wchar_t* frequency, int value)
    {
        return Channel{ frequency, value, true };
    }

    Channel EmptyRssi(const wchar_t* frequency)
    {
        return Channel{ frequency, 0, false };
    }

    std::vector<Dongle> CreatePreviewDongles()
    {
        std::vector<Dongle> dongles{
            { L"8DD7542E23-CAT", Role::Cat,
              { Rssi(L"02", -54), Rssi(L"78", -59), Rssi(L"60", -51),
                Rssi(L"48", -50), Rssi(L"13", -54), Rssi(L"43", -50),
                Rssi(L"24", -54) }, L"750", L"USB-8438", L"LHR-DDDD4444" },
            { L"7D63A04C12-DYX", Role::Stock,
              { EmptyRssi(L"09"), EmptyRssi(L"34"), EmptyRssi(L"62"),
                EmptyRssi(L"14"), EmptyRssi(L"47"), EmptyRssi(L"25"),
                EmptyRssi(L"70") }, L"—", L"USB-5C20", L"LHR-6A17C932",
              false, true },
            { L"4D6655F8C3-CAT", Role::Cat,
              { Rssi(L"07", -54), Rssi(L"36", -54), Rssi(L"52", -55),
                Rssi(L"16", -52), Rssi(L"67", -60), Rssi(L"26", -53),
                Rssi(L"73", -62) }, L"750", L"USB-8438", L"LHR-9D6CCDE8" },
            { L"8787D73378-CAT", Role::Cat,
              { Rssi(L"40", -58), Rssi(L"21", -57), Rssi(L"61", -54),
                Rssi(L"56", -55), Rssi(L"27", -57), Rssi(L"06", -52),
                Rssi(L"72", -54) }, L"0", L"USB-8438", L"LHR-FA2D0415" },
            { L"85AFF0338F-CAT", Role::Cat,
              { Rssi(L"44", -61), Rssi(L"69", -67), Rssi(L"15", -59),
                Rssi(L"05", -60), Rssi(L"50", -63), Rssi(L"59", -68),
                Rssi(L"30", -68) }, L"0", L"USB-8438", L"LHR-BF3852F8" },
            { L"C42F0A4BC7-CAT", Role::Cat,
              { Rssi(L"55", -53), Rssi(L"63", -52), Rssi(L"74", -54),
                Rssi(L"33", -54), Rssi(L"41", -54), Rssi(L"22", -58),
                Rssi(L"04", -57) }, L"750", L"USB-8438", L"LHR-5B18EA30" },
            { L"C9CF2D8784-CAT", Role::Cat,
              { EmptyRssi(L"11"), EmptyRssi(L"45"), EmptyRssi(L"53"),
                EmptyRssi(L"18"), EmptyRssi(L"32"), EmptyRssi(L"71"),
                EmptyRssi(L"66") }, L"750", L"USB-8438", L"", true },
            { L"4818605986-CAT", Role::Cat,
              { Rssi(L"31", -62), Rssi(L"19", -58), Rssi(L"10", -61),
                Rssi(L"75", -59), Rssi(L"37", -59), Rssi(L"47", -56),
                Rssi(L"58", -71) }, L"750", L"USB-8438", L"LHR-092B917E" },
            { L"413C15563C-CAT", Role::Cat,
              { EmptyRssi(L"28"), EmptyRssi(L"23"), EmptyRssi(L"68"),
                EmptyRssi(L"03"), EmptyRssi(L"46"), EmptyRssi(L"35"),
                EmptyRssi(L"57") }, L"750", L"USB-8438", L"", true },
            { L"033DA3198E-CAT", Role::Cat,
              { Rssi(L"76", -51), Rssi(L"29", -52), Rssi(L"17", -50),
                Rssi(L"51", -49), Rssi(L"12", -54), Rssi(L"38", -56),
                Rssi(L"65", -58) }, L"0", L"USB-8438", L"LHR-3AE41C2D" },
            { L"0F5F0471C8-CAT", Role::Cat,
              { Rssi(L"04", -47), Rssi(L"07", -49), Rssi(L"38", -52),
                Rssi(L"16", -48), Rssi(L"24", -53), Rssi(L"26", -55),
                Rssi(L"36", -50) }, L"750", L"USB-8438", L"LHR-78CF840E" },
            { L"0F5F04E6C7-CAT", Role::Cat,
              { Rssi(L"05", -52), Rssi(L"13", -54), Rssi(L"16", -57),
                Rssi(L"22", -51), Rssi(L"28", -50), Rssi(L"35", -56),
                Rssi(L"00", -53) }, L"0", L"USB-8438", L"LHR-E2E110C4" },
            { L"4AA71EE39F-CAT", Role::Cat,
              { Rssi(L"03", -45), Rssi(L"46", -49), Rssi(L"35", -51),
                Rssi(L"57", -47), Rssi(L"28", -50), Rssi(L"23", -48),
                Rssi(L"68", -53) }, L"750", L"USB-8438", L"LHR-1234ABCD" }
        };
        for (Dongle& dongle : dongles)
        {
            dongle.trackerConnected = !dongle.tracker.empty();
        }
        // Hop plan of the preview fleet: applied everywhere except one CAT
        // the plan has not reached and one whose firmware predates it.
        int catIndex = 0;
        for (Dongle& dongle : dongles)
        {
            if (dongle.role != Role::Cat) continue;
            dongle.hopSupport = L"SUPPORTED";
            dongle.firmwareVersion = L"1.4.0";
            dongle.hopAnchor = catIndex % 7;
            dongle.hopPlanAnchor = dongle.hopAnchor;
            dongle.hopCorrections = 1;
            dongle.hopRecommended = dongle.hopAnchor;
            dongle.hopState = L"APPLIED";
            if (catIndex == 1)
            {
                dongle.hopPlanAnchor = -1;
                dongle.hopCorrections = 0;
                dongle.hopRecommended = (dongle.hopAnchor + 3) % 7;
                dongle.hopState = L"STALE";
            }
            else if (catIndex == 2)
            {
                dongle.hopSupport = L"UNSUPPORTED";
                dongle.firmwareVersion = L"1.3.20";
                dongle.hopPlanAnchor = -1;
                dongle.hopCorrections = -1;
                dongle.hopRecommended = -1;
                dongle.hopState = L"UNSUPPORTED";
            }
            ++catIndex;
        }
        return dongles;
    }

    HRESULT CreateTextFormat(
        float size,
        DWRITE_FONT_WEIGHT weight,
        IDWriteTextFormat** result)
    {
        HRESULT hr = state.writeFactory->CreateTextFormat(
            L"Segoe UI Variable Text",
            nullptr,
            weight,
            DWRITE_FONT_STYLE_NORMAL,
            DWRITE_FONT_STRETCH_NORMAL,
            size,
            L"en-US",
            result);
        if (FAILED(hr))
        {
            hr = state.writeFactory->CreateTextFormat(
                L"Segoe UI",
                nullptr,
                weight,
                DWRITE_FONT_STYLE_NORMAL,
                DWRITE_FONT_STRETCH_NORMAL,
                size,
                L"en-US",
                result);
        }
        if (SUCCEEDED(hr))
        {
            (*result)->SetWordWrapping(DWRITE_WORD_WRAPPING_NO_WRAP);
            (*result)->SetParagraphAlignment(DWRITE_PARAGRAPH_ALIGNMENT_CENTER);
        }
        return hr;
    }

    HRESULT CreateDeviceIndependentResources()
    {
        D2D1_FACTORY_OPTIONS factoryOptions{};
        HRESULT hr = D2D1CreateFactory(
            D2D1_FACTORY_TYPE_SINGLE_THREADED,
            __uuidof(ID2D1Factory1),
            &factoryOptions,
            reinterpret_cast<void**>(state.d2dFactory.ReleaseAndGetAddressOf()));
        if (FAILED(hr)) return hr;

        hr = DWriteCreateFactory(
            DWRITE_FACTORY_TYPE_SHARED,
            __uuidof(IDWriteFactory),
            reinterpret_cast<IUnknown**>(state.writeFactory.ReleaseAndGetAddressOf()));
        if (FAILED(hr)) return hr;

        hr = CoCreateInstance(
            CLSID_WICImagingFactory,
            nullptr,
            CLSCTX_INPROC_SERVER,
            IID_PPV_ARGS(state.wicFactory.ReleaseAndGetAddressOf()));
        if (FAILED(hr)) return hr;

        hr = CreateTextFormat(12.0f, DWRITE_FONT_WEIGHT_MEDIUM, state.fonts.title.ReleaseAndGetAddressOf());
        if (FAILED(hr)) return hr;
        hr = CreateTextFormat(12.5f, DWRITE_FONT_WEIGHT_MEDIUM, state.fonts.bodyMedium.ReleaseAndGetAddressOf());
        if (FAILED(hr)) return hr;
        hr = CreateTextFormat(11.0f, DWRITE_FONT_WEIGHT_NORMAL, state.fonts.smallText.ReleaseAndGetAddressOf());
        if (FAILED(hr)) return hr;
        hr = CreateTextFormat(10.5f, DWRITE_FONT_WEIGHT_MEDIUM, state.fonts.tiny.ReleaseAndGetAddressOf());
        if (FAILED(hr)) return hr;
        hr = CreateTextFormat(
            14.0f, DWRITE_FONT_WEIGHT_MEDIUM,
            state.fonts.channel.ReleaseAndGetAddressOf());
        if (FAILED(hr)) return hr;
        hr = CreateTextFormat(16.0f, DWRITE_FONT_WEIGHT_SEMI_BOLD,
            state.fonts.dialogTitle.ReleaseAndGetAddressOf());
        if (FAILED(hr)) return hr;
        hr = CreateTextFormat(13.0f, DWRITE_FONT_WEIGHT_NORMAL,
            state.fonts.dialogBody.ReleaseAndGetAddressOf());
        if (FAILED(hr)) return hr;
        return CreateTextFormat(12.0f, DWRITE_FONT_WEIGHT_NORMAL,
            state.fonts.dialogMeta.ReleaseAndGetAddressOf());
    }

    HRESULT CreateIconBitmap()
    {
        // Load the nearest larger native ICO frame and let Direct2D perform
        // the one small downscale. This matches Chromium's smooth PNG path
        // better than asking USER32 to synthesize a non-native 17/21px icon.
        const int physicalSize = std::max(1, ScaleLogical(17, state.dpi));
        const int sourceSize = physicalSize <= 16 ? 16
            : physicalSize <= 20 ? 20
            : physicalSize <= 24 ? 24
            : physicalSize <= 32 ? 32
            : physicalSize <= 48 ? 48
            : physicalSize <= 64 ? 64
            : physicalSize <= 128 ? 128
            : 256;
        HICON icon = reinterpret_cast<HICON>(LoadImageW(
            state.instance,
            MAKEINTRESOURCEW(ApplicationIconResource),
            IMAGE_ICON,
            sourceSize,
            sourceSize,
            LR_DEFAULTCOLOR));
        if (!icon) return HRESULT_FROM_WIN32(GetLastError());

        ComPtr<IWICBitmap> bitmap;
        HRESULT hr = state.wicFactory->CreateBitmapFromHICON(icon, &bitmap);
        DestroyIcon(icon);
        if (FAILED(hr)) return hr;

        ComPtr<IWICFormatConverter> converter;
        hr = state.wicFactory->CreateFormatConverter(&converter);
        if (FAILED(hr)) return hr;
        hr = converter->Initialize(
            bitmap.Get(),
            GUID_WICPixelFormat32bppPBGRA,
            WICBitmapDitherTypeNone,
            nullptr,
            0.0,
            WICBitmapPaletteTypeMedianCut);
        if (FAILED(hr)) return hr;
        return state.target->CreateBitmapFromWicBitmap(
            converter.Get(),
            nullptr,
            state.icon.ReleaseAndGetAddressOf());
    }

    std::vector<float> GaussianBlurMask(
        const std::vector<float>& source,
        int width,
        int height,
        float sigma)
    {
        if (sigma <= 0.01f) return source;
        const int radius = std::max(1, static_cast<int>(std::ceil(3.0f * sigma)));
        std::vector<float> kernel(static_cast<std::size_t>(radius * 2 + 1));
        float kernelSum = 0.0f;
        for (int offset = -radius; offset <= radius; ++offset)
        {
            const float distance = static_cast<float>(offset);
            const float value = std::exp(-(distance * distance) / (2.0f * sigma * sigma));
            kernel[static_cast<std::size_t>(offset + radius)] = value;
            kernelSum += value;
        }
        for (float& value : kernel) value /= kernelSum;

        const std::size_t pixelCount = static_cast<std::size_t>(width)
            * static_cast<std::size_t>(height);
        std::vector<float> horizontal(pixelCount, 0.0f);
        std::vector<float> result(pixelCount, 0.0f);
        for (int y = 0; y < height; ++y)
        {
            for (int x = 0; x < width; ++x)
            {
                float value = 0.0f;
                for (int offset = -radius; offset <= radius; ++offset)
                {
                    const int sampleX = std::clamp(x + offset, 0, width - 1);
                    value += source[static_cast<std::size_t>(y) * static_cast<std::size_t>(width)
                        + static_cast<std::size_t>(sampleX)]
                        * kernel[static_cast<std::size_t>(offset + radius)];
                }
                horizontal[static_cast<std::size_t>(y) * static_cast<std::size_t>(width)
                    + static_cast<std::size_t>(x)] = value;
            }
        }
        for (int y = 0; y < height; ++y)
        {
            for (int x = 0; x < width; ++x)
            {
                float value = 0.0f;
                for (int offset = -radius; offset <= radius; ++offset)
                {
                    const int sampleY = std::clamp(y + offset, 0, height - 1);
                    value += horizontal[static_cast<std::size_t>(sampleY) * static_cast<std::size_t>(width)
                        + static_cast<std::size_t>(x)]
                        * kernel[static_cast<std::size_t>(offset + radius)];
                }
                result[static_cast<std::size_t>(y) * static_cast<std::size_t>(width)
                    + static_cast<std::size_t>(x)] = value;
            }
        }
        return result;
    }

    HRESULT CreatePanelShadowBitmap()
    {
        constexpr float AtlasLogicalSize = 56.0f;
        constexpr float AtlasCenter = AtlasLogicalSize * 0.5f;
        constexpr float PanelHalfSize = 16.0f;
        constexpr float PanelRadius = 10.0f;
        const float scale = static_cast<float>(state.dpi) / 96.0f;
        const int width = std::max(1, ScaleLogical(static_cast<int>(AtlasLogicalSize), state.dpi));
        const int height = width;
        const std::size_t pixelCount = static_cast<std::size_t>(width)
            * static_cast<std::size_t>(height);
        std::vector<float> mask(pixelCount, 0.0f);
        for (int y = 0; y < height; ++y)
        {
            for (int x = 0; x < width; ++x)
            {
                const float logicalX = (static_cast<float>(x) + 0.5f) / scale;
                const float logicalY = (static_cast<float>(y) + 0.5f) / scale;
                const float qx = std::abs(logicalX - AtlasCenter)
                    - (PanelHalfSize - PanelRadius);
                const float qy = std::abs(logicalY - AtlasCenter)
                    - (PanelHalfSize - PanelRadius);
                const float outsideX = std::max(qx, 0.0f);
                const float outsideY = std::max(qy, 0.0f);
                const float signedDistance = std::sqrt(
                    outsideX * outsideX + outsideY * outsideY)
                    + std::min(std::max(qx, qy), 0.0f)
                    - PanelRadius;
                mask[static_cast<std::size_t>(y) * static_cast<std::size_t>(width)
                    + static_cast<std::size_t>(x)] = std::clamp(
                        0.5f - signedDistance * scale,
                        0.0f,
                        1.0f);
            }
        }

        // Chromium's two CSS box shadows are represented by two independent
        // Gaussian masks. Keeping this in a cached nine-slice bitmap gives us
        // the same soft falloff without paying any blur cost while painting.
        const std::vector<float> broad = GaussianBlurMask(mask, width, height, 3.0f * scale);
        const std::vector<float> tight = GaussianBlurMask(mask, width, height, 1.0f * scale);
        std::vector<std::uint8_t> pixels(pixelCount * 4U, 0U);
        const std::uint32_t shadowInk = ShadowInk;
        const float red = static_cast<float>((shadowInk >> 16U) & 0xFFU);
        const float green = static_cast<float>((shadowInk >> 8U) & 0xFFU);
        const float blue = static_cast<float>(shadowInk & 0xFFU);
        for (std::size_t index = 0; index < pixelCount; ++index)
        {
            const float broadAlpha = std::clamp(broad[index] * 0.06f, 0.0f, 1.0f);
            const float tightAlpha = std::clamp(tight[index] * 0.03f, 0.0f, 1.0f);
            const float alpha = 1.0f - (1.0f - broadAlpha) * (1.0f - tightAlpha);
            pixels[index * 4U + 0U] = static_cast<std::uint8_t>(std::lround(blue * alpha));
            pixels[index * 4U + 1U] = static_cast<std::uint8_t>(std::lround(green * alpha));
            pixels[index * 4U + 2U] = static_cast<std::uint8_t>(std::lround(red * alpha));
            pixels[index * 4U + 3U] = static_cast<std::uint8_t>(std::lround(255.0f * alpha));
        }

        const D2D1_BITMAP_PROPERTIES properties = D2D1::BitmapProperties(
            D2D1::PixelFormat(
                DXGI_FORMAT_B8G8R8A8_UNORM,
                D2D1_ALPHA_MODE_PREMULTIPLIED),
            static_cast<float>(state.dpi),
            static_cast<float>(state.dpi));
        return state.target->CreateBitmap(
            D2D1::SizeU(static_cast<UINT32>(width), static_cast<UINT32>(height)),
            pixels.data(),
            static_cast<UINT32>(width * 4),
            properties,
            state.panelShadow.ReleaseAndGetAddressOf());
    }

    HRESULT CreateHwndRenderTarget(D2D1_SIZE_U size)
    {
        const D2D1_RENDER_TARGET_PROPERTIES properties = D2D1::RenderTargetProperties(
            D2D1_RENDER_TARGET_TYPE_DEFAULT,
            D2D1::PixelFormat(DXGI_FORMAT_UNKNOWN, D2D1_ALPHA_MODE_UNKNOWN),
            static_cast<float>(state.dpi),
            static_cast<float>(state.dpi));
        const D2D1_HWND_RENDER_TARGET_PROPERTIES windowProperties =
            D2D1::HwndRenderTargetProperties(
                state.window,
                size,
                static_cast<D2D1_PRESENT_OPTIONS>(
                    D2D1_PRESENT_OPTIONS_RETAIN_CONTENTS
                    | D2D1_PRESENT_OPTIONS_IMMEDIATELY));
        HRESULT hr = state.d2dFactory->CreateHwndRenderTarget(
            properties,
            windowProperties,
            state.hwndTarget.ReleaseAndGetAddressOf());
        if (FAILED(hr)) return hr;
        return state.hwndTarget.As(&state.target);
    }

    HRESULT EnsureDeviceResources()
    {
        if (state.target) return S_OK;

        RECT client{};
        GetClientRect(state.window, &client);
        const D2D1_SIZE_U size = D2D1::SizeU(
            static_cast<UINT32>(std::max<LONG>(1, client.right - client.left)),
            static_cast<UINT32>(std::max<LONG>(1, client.bottom - client.top)));
        HRESULT hr = CreateHwndRenderTarget(size);
        if (FAILED(hr)) return hr;
        state.target->SetTextAntialiasMode(D2D1_TEXT_ANTIALIAS_MODE_CLEARTYPE);
        hr = state.target->CreateSolidColorBrush(
            Color(Ink),
            state.brush.ReleaseAndGetAddressOf());
        if (FAILED(hr))
        {
            DiscardDeviceResources();
            return hr;
        }
        // The application icon is decorative. A WIC/driver-specific decoding
        // failure must never prevent the complete Direct2D surface from being
        // presented.
        CreateIconBitmap();
        CreatePanelShadowBitmap();
        Audit(
            L"render.presentation_ready",
            { { L"active", L"d2d-hwnd+drag-overlay" },
              { L"buffer_count", L"1" } });
        return S_OK;
    }

    void DiscardDeviceResources()
    {
        state.drawingTargetOverride = nullptr;
        state.drawingBrushOverride = nullptr;
        state.rowBitmapCache.clear();
        state.motionChromeBitmapCache = {};
        state.tableBottomClipLayer.Reset();
        state.tableInnerClipGeometry.Reset();
        state.tableInnerClipRectangle = {};
        state.tableInnerClipRadius = -1.0f;
        state.tableCornerMaskGeometry.Reset();
        state.tableOuterCornerMaskGeometry.Reset();
        state.tableCornerFrameGeometry.Reset();
        state.tableCornerMaskInset = -1.0f;
        state.panelShadow.Reset();
        state.buttonCorners = {};
        state.icon.Reset();
        state.brush.Reset();
        state.target.Reset();
        state.hwndTarget.Reset();
    }

    void DiscardAllGraphicsResources()
    {
        DiscardDeviceResources();
        state.fonts.title.Reset();
        state.fonts.bodyMedium.Reset();
        state.fonts.smallText.Reset();
        state.fonts.tiny.Reset();
        state.fonts.channel.Reset();
        state.fonts.dialogTitle.Reset();
        state.fonts.dialogBody.Reset();
        state.fonts.dialogMeta.Reset();
        state.textLayoutCache.clear();
        state.textLayoutOrder.clear();
        state.themeIconStrokeStyle.Reset();
        state.wicFactory.Reset();
        state.writeFactory.Reset();
        state.d2dFactory.Reset();
    }

    void FlushThemePreference()
    {
        if (!state.themePreferenceDirty) return;
        state.themePreferenceDirty = false;
        if (!StoreThemePreference(currentTheme))
        {
            Audit(
                L"ui.theme.persistence_failed",
                { { L"theme", DarkThemeEnabled() ? L"dark" : L"light" } });
        }
    }

    void SetTheme(Theme theme, bool persist)
    {
        const bool changed = currentTheme != theme;
        if (!changed) return;

        const double now = AnimationTimeSeconds();
        AdvanceThemeAnimation(now);
        ThemeAnimation& animation = state.themeAnimation;
        animation.from = animation.value;
        animation.target = theme == Theme::Dark ? 1.0f : 0.0f;
        const float distance = std::abs(animation.target - animation.from);
        animation.startedAt = now;
        animation.duration = std::max(
            1.0 / 240.0,
            ThemeAnimationDurationSeconds * static_cast<double>(distance));
        animation.animating = distance > 0.001f;

        currentTheme = theme;
        state.themeNativeUpdatePending = true;
        if (animation.animating)
        {
            // Seed the first visible step immediately. Waiting for the next
            // DWM cadence made a quick click feel unresponsive even though no
            // expensive work remained in the handler.
            animation.startedAt -= std::min(
                ThemeAnimationImmediateLeadSeconds,
                animation.duration * 0.25);
            AdvanceThemeAnimation(now);
        }
        else
        {
            ApplyPendingNativeThemeUpdate();
        }
        // Palette selection is resolved by the shared brush at draw time and
        // every bitmap cache signature contains the theme bit. Do not destroy
        // the Direct2D target here: that was the source of the pause on rapid
        // clicks.
        if (persist)
        {
            // Persist only the final choice during normal shutdown. Rapid
            // toggles therefore perform no registry I/O on the UI thread.
            state.themePreferenceDirty = true;
        }
        Audit(
            L"ui.theme.changed",
            {
                { L"theme", DarkThemeEnabled() ? L"dark" : L"light" },
                { L"persist", persist ? L"1" : L"0" },
            });
        if (IsWindow(state.window))
        {
            InvalidateRect(state.window, nullptr, FALSE);
            UpdateWindow(state.window);
        }
        ScheduleRowAnimationFrame();
    }

    void ToggleTheme()
    {
        SetTheme(
            DarkThemeEnabled() ? Theme::Light : Theme::Dark,
            !PreviewMode());
    }

    ID2D1SolidColorBrush* Brush(std::uint32_t rgb, float alpha = 1.0f)
    {
        ID2D1SolidColorBrush* brush = state.drawingBrushOverride != nullptr
            ? state.drawingBrushOverride
            : state.brush.Get();
        brush->SetColor(Color(rgb, alpha));
        return brush;
    }

    float SnapToPhysicalPixel(float value)
    {
        const float scale = static_cast<float>(state.dpi) / 96.0f;
        return std::round(value * scale) / scale;
    }

    D2D1_RECT_F SnapToPhysicalPixels(const D2D1_RECT_F& rectangle)
    {
        return D2D1::RectF(
            SnapToPhysicalPixel(rectangle.left),
            SnapToPhysicalPixel(rectangle.top),
            SnapToPhysicalPixel(rectangle.right),
            SnapToPhysicalPixel(rectangle.bottom));
    }

    float PanelCornerRadius()
    {
        // A 10-DIP radius is 12.5 physical pixels at 125% DPI. Keeping that
        // half-pixel radius while the frame itself is exactly one physical
        // pixel makes the inner and outer antialias masks fall on different
        // samples. Snap the radius as well as the rectangle so both curves
        // remain one physical pixel apart around the complete arc.
        return SnapToPhysicalPixel(10.0f);
    }

    void FillRect(const D2D1_RECT_F& rectangle, std::uint32_t rgb, float alpha = 1.0f)
    {
        DrawingTarget()->FillRectangle(rectangle, Brush(rgb, alpha));
    }

    void FillRound(const D2D1_RECT_F& rectangle, float radius, std::uint32_t rgb, float alpha = 1.0f)
    {
        DrawingTarget()->FillRoundedRectangle(
            D2D1::RoundedRect(rectangle, radius, radius),
            Brush(rgb, alpha));
    }

    void StrokeRound(
        const D2D1_RECT_F& rectangle,
        float radius,
        std::uint32_t rgb,
        float width = 1.0f,
        float alpha = 1.0f)
    {
        D2D1_RECT_F strokeRectangle = SnapToPhysicalPixels(rectangle);
        const float inset = width * 0.5f;
        strokeRectangle.left += inset;
        strokeRectangle.top += inset;
        strokeRectangle.right -= inset;
        strokeRectangle.bottom -= inset;
        if (strokeRectangle.right <= strokeRectangle.left
            || strokeRectangle.bottom <= strokeRectangle.top)
        {
            return;
        }
        DrawingTarget()->DrawRoundedRectangle(
            D2D1::RoundedRect(
                strokeRectangle,
                std::max(0.0f, radius - inset),
                std::max(0.0f, radius - inset)),
            Brush(rgb, alpha),
            width);
    }

    // Share of the pixel (x, y) covered by a disc of the given radius, centred
    // at (center, center). Everything is in physical pixels; only the upper
    // left quadrant is asked for.
    float DiscCoverage(int x, int y, float center, float radius)
    {
        constexpr int Slices = 64;
        float covered = 0.0f;
        for (int slice = 0; slice < Slices; ++slice)
        {
            const float dy = center - (static_cast<float>(y)
                + (static_cast<float>(slice) + 0.5f) / static_cast<float>(Slices));
            if (dy >= radius) continue;
            const float edge = center - std::sqrt(radius * radius - dy * dy);
            covered += std::clamp(static_cast<float>(x + 1) - edge, 0.0f, 1.0f);
        }
        return covered / static_cast<float>(Slices);
    }

    // Three tiles side by side, each a complete disc of 2 * radius pixels:
    // the silhouette, the one-pixel outline and the surface inside it.
    enum class CornerMask { Silhouette, Outline, Surface };

    ID2D1Bitmap* ButtonCornerAtlas(int radius)
    {
        CornerMaskCache& cache = state.dragOverlayD2dContext
                && DrawingTarget() == state.dragOverlayD2dContext.Get()
            ? state.dragOverlayButtonCorners
            : state.buttonCorners;
        if (cache.atlas && cache.radius == radius) return cache.atlas.Get();
        cache = {};
        const int tile = radius * 2;
        std::vector<std::uint8_t> pixels(
            static_cast<std::size_t>(tile * 3) * static_cast<std::size_t>(tile) * 4U);
        for (int y = 0; y < tile; ++y)
        {
            for (int x = 0; x < tile; ++x)
            {
                const int quadrantX = std::min(x, tile - 1 - x);
                const int quadrantY = std::min(y, tile - 1 - y);
                const float center = static_cast<float>(radius);
                const float outer = DiscCoverage(quadrantX, quadrantY, center, center);
                const float inner = DiscCoverage(quadrantX, quadrantY, center, center - 1.0f);
                // The surface is painted over the outline, so the outline
                // weight is chosen to leave exactly (outer - inner) of it and
                // (1 - outer) of whatever lies behind the button.
                const float outline = inner >= 1.0f
                    ? 1.0f
                    : (outer - inner) / (1.0f - inner);
                const std::array<float, 3> values = { outer, outline, inner };
                for (std::size_t index = 0; index < values.size(); ++index)
                {
                    const std::size_t offset = (static_cast<std::size_t>(y * tile * 3 + x)
                        + index * static_cast<std::size_t>(tile)) * 4U;
                    const auto value = static_cast<std::uint8_t>(std::lround(
                        std::clamp(values[index], 0.0f, 1.0f) * 255.0f));
                    std::fill_n(pixels.begin() + static_cast<std::ptrdiff_t>(offset), 4, value);
                }
            }
        }
        const D2D1_BITMAP_PROPERTIES properties = D2D1::BitmapProperties(
            D2D1::PixelFormat(
                DXGI_FORMAT_B8G8R8A8_UNORM,
                D2D1_ALPHA_MODE_PREMULTIPLIED),
            static_cast<float>(state.dpi),
            static_cast<float>(state.dpi));
        if (FAILED(DrawingTarget()->CreateBitmap(
                D2D1::SizeU(static_cast<UINT32>(tile * 3), static_cast<UINT32>(tile)),
                pixels.data(),
                static_cast<UINT32>(tile * 3 * 4),
                properties,
                cache.atlas.ReleaseAndGetAddressOf())))
        {
            return nullptr;
        }
        cache.radius = radius;
        return cache.atlas.Get();
    }

    void FillCornerMask(
        ID2D1Bitmap* atlas,
        CornerMask mask,
        const D2D1_RECT_F& rectangle,
        float radius,
        std::uint32_t rgb)
    {
        const float inset = mask == CornerMask::Surface ? state.layout.hairline : 0.0f;
        FillRect(D2D1::RectF(rectangle.left + radius, rectangle.top + inset,
            rectangle.right - radius, rectangle.bottom - inset), rgb);
        FillRect(D2D1::RectF(rectangle.left + inset, rectangle.top + radius,
            rectangle.left + radius, rectangle.bottom - radius), rgb);
        FillRect(D2D1::RectF(rectangle.right - radius, rectangle.top + radius,
            rectangle.right - inset, rectangle.bottom - radius), rgb);
        const float tile = static_cast<float>(mask) * 2.0f * radius;
        for (const bool right : { false, true })
        {
            for (const bool bottom : { false, true })
            {
                const float left = right ? rectangle.right - radius : rectangle.left;
                const float top = bottom ? rectangle.bottom - radius : rectangle.top;
                const float sourceLeft = tile + (right ? radius : 0.0f);
                const float sourceTop = bottom ? radius : 0.0f;
                DrawingTarget()->FillOpacityMask(
                    atlas,
                    Brush(rgb),
                    D2D1_OPACITY_MASK_CONTENT_GRAPHICS,
                    D2D1::RectF(left, top, left + radius, top + radius),
                    D2D1::RectF(sourceLeft, sourceTop,
                        sourceLeft + radius, sourceTop + radius));
            }
        }
    }

    // A button on whole physical pixels: a one-pixel outline around a surface,
    // or a single colour when both are the same. Direct2D's own antialiasing of
    // two nested rounded rectangles is off by up to 17 % of a pixel on the GPU;
    // a dark one-pixel outline then showed as beads on the corners.
    void FillButtonShape(
        const D2D1_RECT_F& rectangle,
        float radius,
        std::uint32_t outline,
        std::uint32_t surface)
    {
        const float inset = state.layout.hairline;
        ID2D1Bitmap* const atlas =
            Width(rectangle) >= radius * 2.0f && Height(rectangle) >= radius * 2.0f
            ? ButtonCornerAtlas(static_cast<int>(std::lround(
                radius * static_cast<float>(state.dpi) / 96.0f)))
            : nullptr;
        if (atlas == nullptr)
        {
            FillRound(rectangle, radius, outline);
            if (outline == surface) return;
            const auto inner = D2D1::RectF(rectangle.left + inset, rectangle.top + inset,
                rectangle.right - inset, rectangle.bottom - inset);
            if (Width(inner) > 0.0f && Height(inner) > 0.0f)
                FillRound(inner, std::max(0.0f, radius - inset), surface);
            return;
        }
        // Opacity masks require aliased edges; the masks carry the coverage.
        const D2D1_ANTIALIAS_MODE previousMode = DrawingTarget()->GetAntialiasMode();
        DrawingTarget()->SetAntialiasMode(D2D1_ANTIALIAS_MODE_ALIASED);
        if (outline == surface)
        {
            FillCornerMask(atlas, CornerMask::Silhouette, rectangle, radius, surface);
        }
        else
        {
            FillCornerMask(atlas, CornerMask::Outline, rectangle, radius, outline);
            FillCornerMask(atlas, CornerMask::Surface, rectangle, radius, surface);
        }
        DrawingTarget()->SetAntialiasMode(previousMode);
    }

    ComPtr<IDWriteTextLayout> CachedTextLayout(
        const std::wstring& text,
        IDWriteTextFormat* format,
        float width,
        float height,
        DWRITE_TEXT_ALIGNMENT alignment)
    {
        if (text.empty() || format == nullptr || !state.writeFactory) return {};
        const float layoutWidth = std::max(1.0f, width);
        const float layoutHeight = std::max(1.0f, height);
        TextLayoutKey key{
            text,
            format,
            static_cast<int>(std::llround(layoutWidth * 1024.0f)),
            static_cast<int>(std::llround(layoutHeight * 1024.0f)),
            alignment
        };
        const auto cached = state.textLayoutCache.find(key);
        if (cached != state.textLayoutCache.end()) return cached->second;

        // Live RSSI can produce many different strings over
        // a long session. Keep the cache bounded instead of retaining every
        // historical value until process exit.
        constexpr std::size_t MaximumCachedTextLayouts = 2048;
        while (state.textLayoutCache.size() >= MaximumCachedTextLayouts
            && !state.textLayoutOrder.empty())
        {
            state.textLayoutCache.erase(state.textLayoutOrder.front());
            state.textLayoutOrder.pop_front();
        }

        format->SetTextAlignment(alignment);
        ComPtr<IDWriteTextLayout> layout;
        const HRESULT result = state.writeFactory->CreateTextLayout(
            text.c_str(),
            static_cast<UINT32>(text.size()),
            format,
            layoutWidth,
            layoutHeight,
            layout.GetAddressOf());
        if (FAILED(result)) return {};
        state.textLayoutOrder.push_back(key);
        state.textLayoutCache.emplace(std::move(key), layout);
        return layout;
    }

    void DrawTextBlock(
        const std::wstring& text,
        const D2D1_RECT_F& rectangle,
        IDWriteTextFormat* format,
        std::uint32_t color,
        DWRITE_TEXT_ALIGNMENT alignment = DWRITE_TEXT_ALIGNMENT_LEADING,
        float opacity = 1.0f)
    {
        ComPtr<IDWriteTextLayout> layout = CachedTextLayout(
            text,
            format,
            Width(rectangle),
            Height(rectangle),
            alignment);
        if (layout)
        {
            DrawingTarget()->DrawTextLayout(
                D2D1::Point2F(rectangle.left, rectangle.top),
                layout.Get(),
                Brush(color, std::clamp(opacity, 0.0f, 1.0f)),
                // Match normal Web/CSS text overflow: structural containers,
                // not individual cell rectangles, own clipping.
                D2D1_DRAW_TEXT_OPTIONS_NONE);
            return;
        }

        // Text-layout caching is an optimization only. Preserve the original
        // path if DirectWrite cannot allocate a layout.
        format->SetTextAlignment(alignment);
        DrawingTarget()->DrawTextW(
            text.c_str(),
            static_cast<UINT32>(text.size()),
            format,
            rectangle,
            Brush(color, std::clamp(opacity, 0.0f, 1.0f)),
            D2D1_DRAW_TEXT_OPTIONS_NONE,
            DWRITE_MEASURING_MODE_NATURAL);
    }

    void DrawRoleBadge(
        const std::wstring& text,
        const D2D1_RECT_F& rectangle,
        float radius,
        std::uint32_t background,
        std::uint32_t foreground)
    {
        // Snap the size first so identical heights stay identical at fractional
        // DPI, then place the badge on whole physical pixels.
        const float width = SnapToPhysicalPixel(Width(rectangle));
        const float height = SnapToPhysicalPixel(Height(rectangle));
        const float left = SnapToPhysicalPixel((rectangle.left + rectangle.right - width) * 0.5f);
        const float top = SnapToPhysicalPixel((rectangle.top + rectangle.bottom - height) * 0.5f);
        const D2D1_RECT_F pill = D2D1::RectF(left, top, left + width, top + height);
        FillRound(pill, radius, background);

        const auto layout = CachedTextLayout(text, state.fonts.tiny.Get(), width, height,
            DWRITE_TEXT_ALIGNMENT_CENTER);
        DWRITE_OVERHANG_METRICS ink{};
        if (layout && SUCCEEDED(layout->GetOverhangMetrics(&ink)))
        {
            // Paragraph centring includes the font's ascent/descent whitespace.
            // Centre the visible capitals instead, keeping equal vertical padding.
            DrawingTarget()->DrawTextLayout(
                D2D1::Point2F(left, top + (ink.top - ink.bottom) * 0.5f),
                layout.Get(), Brush(foreground), D2D1_DRAW_TEXT_OPTIONS_NONE);
        }
        else
        {
            DrawTextBlock(text, pill, state.fonts.tiny.Get(), foreground,
                DWRITE_TEXT_ALIGNMENT_CENTER);
        }
    }

    float MeasureTextWidth(const std::wstring& text, IDWriteTextFormat* format)
    {
        if (text.empty() || format == nullptr) return 0.0f;
        ComPtr<IDWriteTextLayout> layout = CachedTextLayout(
            text,
            format,
            2048.0f,
            128.0f,
            DWRITE_TEXT_ALIGNMENT_LEADING);
        if (!layout) return 0.0f;
        DWRITE_TEXT_METRICS metrics{};
        if (FAILED(layout->GetMetrics(&metrics))) return 0.0f;
        return metrics.widthIncludingTrailingWhitespace;
    }

    void DrawHairlineVertical(float x, float top, float bottom, std::uint32_t color)
    {
        x = SnapToPhysicalPixel(x);
        const D2D1_ANTIALIAS_MODE previousMode = DrawingTarget()->GetAntialiasMode();
        DrawingTarget()->SetAntialiasMode(D2D1_ANTIALIAS_MODE_ALIASED);
        FillRect(D2D1::RectF(
            x,
            SnapToPhysicalPixel(top),
            x + state.layout.hairline,
            SnapToPhysicalPixel(bottom)), color);
        DrawingTarget()->SetAntialiasMode(previousMode);
    }

    void DrawHairlineHorizontal(float left, float right, float y, std::uint32_t color)
    {
        y = SnapToPhysicalPixel(y);
        const D2D1_ANTIALIAS_MODE previousMode = DrawingTarget()->GetAntialiasMode();
        DrawingTarget()->SetAntialiasMode(D2D1_ANTIALIAS_MODE_ALIASED);
        FillRect(D2D1::RectF(
            SnapToPhysicalPixel(left),
            y,
            SnapToPhysicalPixel(right),
            y + state.layout.hairline), color);
        DrawingTarget()->SetAntialiasMode(previousMode);
    }

    void DrawPlaceholder(const D2D1_RECT_F& rectangle, float opacity = 1.0f)
    {
        // Rounded geometry antialiases both edges of a one-pixel dash.  At
        // some scroll origins that covered two physical rows.  Every missing
        // value now uses the same square, pixel-snapped one-physical-pixel
        // primitive regardless of its fractional DIP position. Its dedicated
        // muted color and ten-DIP length keep it visibly secondary to data.
        const float centerX = (rectangle.left + rectangle.right) * 0.5f;
        const float centerY = (rectangle.top + rectangle.bottom) * 0.5f;
        const float y = SnapToPhysicalPixel(
            centerY - state.layout.hairline * 0.5f);
        const D2D1_ANTIALIAS_MODE previousMode =
            DrawingTarget()->GetAntialiasMode();
        DrawingTarget()->SetAntialiasMode(D2D1_ANTIALIAS_MODE_ALIASED);
        FillRect(
            D2D1::RectF(
                SnapToPhysicalPixel(centerX - 5.0f),
                y,
                SnapToPhysicalPixel(centerX + 5.0f),
                y + state.layout.hairline),
            MutedLight,
            std::clamp(opacity, 0.0f, 1.0f));
        DrawingTarget()->SetAntialiasMode(previousMode);
    }

    void DrawTrackerValue(
        const Dongle& dongle,
        const D2D1_RECT_F& rectangle,
        IDWriteTextFormat* format,
        std::uint32_t color)
    {
        const float rawProgress = TrackerValueTransitionProgress(dongle);
        if (dongle.trackerTransitionAnimating && rawProgress < 1.0f)
        {
            const float progress = ButtonBusyEase(rawProgress);
            if (dongle.previousTracker.empty())
            {
                DrawPlaceholder(rectangle, 1.0f - progress);
            }
            else
            {
                DrawTextBlock(
                    dongle.previousTracker,
                    rectangle,
                    format,
                    color,
                    DWRITE_TEXT_ALIGNMENT_LEADING,
                    1.0f - progress);
            }
            if (dongle.tracker.empty())
            {
                DrawPlaceholder(rectangle, progress);
            }
            else
            {
                DrawTextBlock(
                    dongle.tracker,
                    rectangle,
                    format,
                    color,
                    DWRITE_TEXT_ALIGNMENT_LEADING,
                    progress);
            }
            return;
        }
        if (dongle.tracker.empty())
        {
            DrawPlaceholder(rectangle);
        }
        else
        {
            DrawTextBlock(dongle.tracker, rectangle, format, color);
        }
    }

    void DrawOptionalValue(
        const std::wstring& text,
        bool available,
        const D2D1_RECT_F& rectangle,
        IDWriteTextFormat* format,
        std::uint32_t color,
        DWRITE_TEXT_ALIGNMENT alignment,
        float opacity)
    {
        if (available)
        {
            DrawTextBlock(
                text,
                rectangle,
                format,
                color,
                alignment,
                opacity);
        }
        else
        {
            DrawPlaceholder(rectangle, opacity);
        }
    }

    void DrawChannelFrequencyValue(
        const Channel& channel,
        const D2D1_RECT_F& rectangle,
        IDWriteTextFormat* format)
    {
        const bool available = !channel.frequency.empty()
            && channel.frequency != L"—";
        const bool previousAvailable = !channel.previousFrequency.empty()
            && channel.previousFrequency != L"—";
        if (ChannelValueAnimationActive(channel)
            && channel.previousFrequency != channel.frequency)
        {
            const float progress = ButtonBusyEase(
                ChannelValueTransitionProgress(channel));
            DrawOptionalValue(
                channel.previousFrequency,
                previousAvailable,
                rectangle,
                format,
                Ink,
                DWRITE_TEXT_ALIGNMENT_CENTER,
                1.0f - progress);
            DrawOptionalValue(
                channel.frequency,
                available,
                rectangle,
                format,
                Ink,
                DWRITE_TEXT_ALIGNMENT_CENTER,
                progress);
            return;
        }
        DrawOptionalValue(
            channel.frequency,
            available,
            rectangle,
            format,
            Ink,
            DWRITE_TEXT_ALIGNMENT_CENTER,
            1.0f);
    }

    void DrawRssiValue(
        const Channel& channel,
        const D2D1_RECT_F& rectangle)
    {
        const std::wstring value = std::to_wstring(channel.rssi) + L" dBm";
        const std::wstring previousValue =
            std::to_wstring(channel.previousRssi) + L" dBm";
        const bool changed = channel.previousHasRssi != channel.hasRssi;
        if (ChannelValueAnimationActive(channel) && changed)
        {
            const float progress = ButtonBusyEase(
                ChannelValueTransitionProgress(channel));
            DrawOptionalValue(
                previousValue,
                channel.previousHasRssi,
                rectangle,
                state.fonts.smallText.Get(),
                Muted,
                DWRITE_TEXT_ALIGNMENT_CENTER,
                1.0f - progress);
            DrawOptionalValue(
                value,
                channel.hasRssi,
                rectangle,
                state.fonts.smallText.Get(),
                Muted,
                DWRITE_TEXT_ALIGNMENT_CENTER,
                progress);
            return;
        }
        DrawOptionalValue(
            value,
            channel.hasRssi,
            rectangle,
            state.fonts.smallText.Get(),
            Muted,
            DWRITE_TEXT_ALIGNMENT_CENTER,
            1.0f);
    }

    void DrawSyncValue(
        const Dongle& dongle,
        const D2D1_RECT_F& rectangle)
    {
        const bool available = !dongle.sync.empty() && dongle.sync != L"—";
        const bool previousAvailable = !dongle.previousSync.empty()
            && dongle.previousSync != L"—";
        if (SyncValueAnimationActive(dongle)
            && dongle.previousSync != dongle.sync)
        {
            const float progress = ButtonBusyEase(
                SyncValueTransitionProgress(dongle));
            DrawOptionalValue(
                dongle.previousSync,
                previousAvailable,
                rectangle,
                state.fonts.bodyMedium.Get(),
                Ink,
                DWRITE_TEXT_ALIGNMENT_CENTER,
                1.0f - progress);
            DrawOptionalValue(
                dongle.sync,
                available,
                rectangle,
                state.fonts.bodyMedium.Get(),
                Ink,
                DWRITE_TEXT_ALIGNMENT_CENTER,
                progress);
            return;
        }
        DrawOptionalValue(
            dongle.sync,
            available,
            rectangle,
            state.fonts.bodyMedium.Get(),
            Ink,
            DWRITE_TEXT_ALIGNMENT_CENTER,
            1.0f);
    }

    void DrawPanel(
        const D2D1_RECT_F& rectangle,
        std::uint32_t borderColor = LineStrong)
    {
        const D2D1_RECT_F panel = SnapToPhysicalPixels(rectangle);
        const float cornerRadius = PanelCornerRadius();
        if (state.panelShadow)
        {
            constexpr float atlasLogicalSize = 56.0f;
            constexpr float atlasHalf = atlasLogicalSize * 0.5f;
            constexpr float shadowMargin = 12.0f;
            constexpr float panelHalf = 16.0f;
            constexpr float shadowOffsetY = 1.0f;
            const D2D1_SIZE_F sourceSize = state.panelShadow->GetSize();
            const float sourceScaleX = sourceSize.width / atlasLogicalSize;
            const float sourceScaleY = sourceSize.height / atlasLogicalSize;
            const float sourceHalfLineX = state.layout.hairline * 0.5f;
            const float sourceHalfLineY = state.layout.hairline * 0.5f;
            const std::array<float, 4> sourceX = {
                0.0f,
                atlasHalf * sourceScaleX - sourceHalfLineX,
                atlasHalf * sourceScaleX + sourceHalfLineX,
                sourceSize.width
            };
            const std::array<float, 4> sourceY = {
                0.0f,
                atlasHalf * sourceScaleY - sourceHalfLineY,
                atlasHalf * sourceScaleY + sourceHalfLineY,
                sourceSize.height
            };
            const std::array<float, 4> destinationX = {
                panel.left - shadowMargin,
                panel.left + panelHalf - state.layout.hairline * 0.5f,
                panel.right - panelHalf + state.layout.hairline * 0.5f,
                panel.right + shadowMargin
            };
            const std::array<float, 4> destinationY = {
                panel.top - shadowMargin + shadowOffsetY,
                panel.top + panelHalf - state.layout.hairline * 0.5f + shadowOffsetY,
                panel.bottom - panelHalf + state.layout.hairline * 0.5f + shadowOffsetY,
                panel.bottom + shadowMargin + shadowOffsetY
            };
            for (std::size_t y = 0; y < 3; ++y)
            {
                for (std::size_t x = 0; x < 3; ++x)
                {
                    DrawingTarget()->DrawBitmap(
                        state.panelShadow.Get(),
                        D2D1::RectF(
                            destinationX[x], destinationY[y],
                            destinationX[x + 1], destinationY[y + 1]),
                        1.0f,
                        D2D1_BITMAP_INTERPOLATION_MODE_LINEAR,
                        D2D1::RectF(
                            sourceX[x], sourceY[y],
                            sourceX[x + 1], sourceY[y + 1]));
                }
            }
        }
        // Build the frame from two nested opaque fills rather than an
        // independent white fill plus an antialiased stroke.  The latter
        // rasterizes two unrelated coverage masks and can leave a light
        // one-physical-pixel seam on the curved edge.  Here the outer fill
        // owns every frame pixel and the white surface is strictly inset.
        const float fillInset = state.layout.hairline;
        FillRound(panel, cornerRadius, borderColor);
        const D2D1_RECT_F panelSurface = D2D1::RectF(
            panel.left + fillInset,
            panel.top + fillInset,
            panel.right - fillInset,
            panel.bottom - fillInset);
        if (panelSurface.right > panelSurface.left
            && panelSurface.bottom > panelSurface.top)
        {
            FillRound(
                panelSurface,
                std::max(0.0f, cornerRadius - fillInset),
                Surface);
        }
    }

    bool Matches(const HitResult& hit, Control control, int row = -1)
    {
        return hit.control == control && (row < 0 || hit.row == row);
    }

    int SpinnerHeadIndex(double now)
    {
        constexpr int segmentCount = 8;
        return static_cast<int>(std::floor(
            std::fmod(now * 1.65, 1.0)
            * static_cast<double>(segmentCount)));
    }

    void DrawSpinner(
        const D2D1_POINT_2F& center,
        std::uint32_t color,
        float opacity = 1.0f)
    {
        constexpr int segmentCount = 8;
        constexpr float pi = 3.14159265358979323846f;
        // The phase comes from the process monotonic clock, not from an
        // action start/deadline. Backend snapshots therefore cannot restart
        // or jump the wheel as they previously did with the countdown.
        const int head = SpinnerHeadIndex(AnimationTimeSeconds());
        for (int segment = 0; segment < segmentCount; ++segment)
        {
            const int distance = (head - segment + segmentCount) % segmentCount;
            const float alpha = 1.0f - static_cast<float>(distance) * 0.105f;
            const float angle = -pi * 0.5f
                + 2.0f * pi * static_cast<float>(segment)
                    / static_cast<float>(segmentCount);
            const float cosine = std::cos(angle);
            const float sine = std::sin(angle);
            DrawingTarget()->DrawLine(
                D2D1::Point2F(center.x + cosine * 3.4f, center.y + sine * 3.4f),
                D2D1::Point2F(center.x + cosine * 5.4f, center.y + sine * 5.4f),
                Brush(
                    color,
                    alpha * std::clamp(opacity, 0.0f, 1.0f)),
                1.35f);
        }
    }

    void DrawScrollbarThumb(const D2D1_RECT_F& thumb, float radius, bool hovered, bool dragging)
    {
        FillRound(thumb, radius,
            dragging ? ScrollbarThumbPressed : hovered ? ScrollbarThumbHover : ScrollbarThumb,
            DarkThemeEnabled() ? 1.0f : dragging ? 0.76f : hovered ? 0.60f : 0.42f);
    }

    void DrawButton(
        const D2D1_RECT_F& rectangle,
        const std::wstring& text,
        bool primary,
        Control control = Control::None,
        int row = -1,
        bool busy = false,
        const std::wstring* previousText = nullptr,
        bool previousPrimary = false)
    {
        // Button edges are static UI geometry.  Keeping every bound on a
        // physical pixel avoids the soft half-pixel fringe that was visible
        // at 125% DPI, while rounded corners retain Direct2D antialiasing.
        const D2D1_RECT_F button = SnapToPhysicalPixels(rectangle);
        ButtonBusyAnimation* transition = nullptr;
        if (control != Control::None)
        {
            transition = &state.buttonBusyAnimations[
                ButtonBusyAnimationKey(control, row)];
            if (busy && (!transition->targetBusy || !transition->semanticHeld))
            {
                transition->semanticHeld = true;
                transition->heldText = previousText != nullptr
                    ? *previousText
                    : text;
                transition->heldPrimary = previousText != nullptr
                    ? previousPrimary
                    : primary;
            }
        }
        const float busyProgress = ButtonBusyProgress(control, row, busy);
        const int busyBlend = static_cast<int>(
            std::lround(busyProgress * 1000.0f));
        const bool semanticHeld = transition != nullptr
            && transition->semanticHeld
            && (busy || busyProgress > ButtonBusyAnimationEpsilon);
        const bool busyPrimary = semanticHeld
            ? transition->heldPrimary
            : primary;
        // During fade-in both endpoints use the captured pre-command
        // semantics. During fade-out the spinner retains that palette while
        // the normal endpoint is already the one final authoritative state.
        const bool normalPrimary = busy && semanticHeld
            ? transition->heldPrimary
            : primary;
        const std::wstring& visibleText = busy && semanticHeld
            ? transition->heldText
            : text;
        const bool visibleTextPrimary = busy && semanticHeld
            ? transition->heldPrimary
            : primary;
        const bool blocked = control != Control::None
            && ActionBlocked({ control, row })
            && !busy;
        const bool interactive = control != Control::None && !busy && !blocked;
        const bool over = interactive && Matches(state.hoveredControl, control, row);
        const bool held = interactive && Matches(state.pressedControl, control, row);
        const bool pressed = held && state.pressedInside;
        const bool hovered = over && state.pressedControl.control == Control::None;
        const std::uint32_t textColor = visibleTextPrimary ? OnAccent : ButtonText;
        const std::uint32_t normalFill = normalPrimary
            ? (pressed ? BluePressed : (hovered ? BlueHover : Blue))
            : pressed
                ? OutlinePressed
                : hovered
                    ? OutlineHover
                    : Surface;
        const std::uint32_t busyFill = busyPrimary
            ? BusyPrimary
            : BusySecondaryFill;
        const std::uint32_t fillColor = BlendColors(busyFill, normalFill, busyBlend, 1000);
        const float radius = SnapToPhysicalPixel(8.0f);
        const float borderOpacity =
            busyProgress * (busyPrimary ? 0.0f : 1.0f)
            + (1.0f - busyProgress) * (normalPrimary ? 0.0f : 1.0f);
        if (borderOpacity > ButtonBusyAnimationEpsilon)
        {
            const std::uint32_t normalBorder = pressed || hovered
                ? ButtonOutlineActive
                : ButtonOutline;
            const auto borderColor = BlendColors(BusySecondaryBorder, normalBorder, busyBlend, 1000);
            FillButtonShape(button, radius, BlendColors(borderColor, fillColor,
                static_cast<unsigned int>(std::lround(borderOpacity * 1000.0f)), 1000),
                fillColor);
        }
        else
        {
            FillButtonShape(button, radius, fillColor, fillColor);
        }

        // Stagger the two opacity ramps slightly so the glyphs never form a
        // muddy text/spinner overlap in the button centre. Geometry and label
        // width remain constant throughout the transition.
        const float textOpacity = std::clamp(
            (0.60f - busyProgress) / 0.60f,
            0.0f,
            1.0f);
        const float spinnerOpacity = std::clamp(
            (busyProgress - 0.20f) / 0.80f,
            0.0f,
            1.0f);
        if (textOpacity > ButtonBusyAnimationEpsilon)
        {
            DrawTextBlock(
                visibleText,
                button,
                state.fonts.bodyMedium.Get(),
                textColor,
                DWRITE_TEXT_ALIGNMENT_CENTER,
                textOpacity);
        }
        if (spinnerOpacity > ButtonBusyAnimationEpsilon)
        {
            DrawSpinner(
                D2D1::Point2F(
                    (button.left + button.right) * 0.5f,
                    (button.top + button.bottom) * 0.5f),
                busyPrimary ? OnAccent : BusySecondaryText,
                spinnerOpacity);
        }
        if (transition != nullptr
            && !busy
            && !transition->animating
            && transition->value <= ButtonBusyAnimationEpsilon)
        {
            transition->semanticHeld = false;
            transition->heldText.clear();
        }
    }

    void CalculateLayout()
    {
        RECT client{};
        GetClientRect(state.window, &client);
        state.layout.width = ToDip(client.right - client.left);
        state.layout.height = ToDip(client.bottom - client.top);
        state.layout.hairline = 96.0f / static_cast<float>(state.dpi);

        const float page = static_cast<float>(LogicalPageInset);
        const TableVerticalMetrics vertical = TableVerticalPixels(
            state.dpi, !IsZoomed(state.window) && state.customTitleBar);
        const float contentTop = ToDip(vertical.contentTop);
        const float contentLeft = page;
        const float contentRight = state.layout.width - page;
        const float toolbarHeight = static_cast<float>(LogicalToolbarHeight);
        const float groupGap = 16.0f;
        const float actionGap = 8.0f;
        const float optimizeWidth = 164.0f;
        const float resetWidth = 104.0f;
        const float bindWidth = 136.0f;
        const float unbindWidth = 132.0f;

        float x = contentLeft;
        state.layout.optimize = D2D1::RectF(x, contentTop, x + optimizeWidth, contentTop + toolbarHeight);
        x += optimizeWidth + actionGap;
        state.layout.reset = D2D1::RectF(x, contentTop, x + resetWidth, contentTop + toolbarHeight);
        state.layout.sync = state.layout.hopPlan = {};
        x += resetWidth;
        const float unbindLeft = contentRight - unbindWidth;
        const float bindLeft = unbindLeft - actionGap - bindWidth;
        const float statsWidth = std::min(248.0f, bindLeft - x - 2 * groupGap);
        const float statsLeft = bindLeft - groupGap - statsWidth;
        state.layout.stats = D2D1::RectF(statsLeft, contentTop,
            statsLeft + statsWidth, contentTop + toolbarHeight);
        state.layout.bindAll = D2D1::RectF(bindLeft, contentTop, bindLeft + bindWidth, contentTop + toolbarHeight);
        state.layout.unbindAll = D2D1::RectF(unbindLeft, contentTop, contentRight, contentTop + toolbarHeight);

        const float tableTop = ToDip(vertical.tableTop);
        const int availableBottom = client.bottom - client.top - vertical.pageInset;
        const int contentBottom = vertical.bodyTop + 1
            + static_cast<int>(state.presentation.dongles.size()) * vertical.rowHeight;
        const float tableBottom = ToDip(std::min(availableBottom, contentBottom));
        state.layout.table = D2D1::RectF(
            contentLeft,
            tableTop,
            contentRight,
            tableBottom);
        state.layout.tableBody = D2D1::RectF(
            state.layout.table.left,
            ToDip(vertical.bodyTop),
            state.layout.table.right,
            state.layout.table.bottom);
        state.layout.rowHeight = ToDip(vertical.rowHeight);

        const float tableWidth = Width(state.layout.table);
        // The action column is 12 DIP wider than its 88 DIP button on each
        // side, so the row buttons stay clear of the scrollbar.
        // The width comes out of the flexible channel columns, not the window.
        const float actionWidth = 112.0f;
        const float fixedWidth = 32.0f + 56.0f + 72.0f + 88.0f + 112.0f + actionWidth;
        const float flexibleWidth = std::max(490.0f, tableWidth - fixedWidth);
        const float dongleWidth = std::max(126.0f, flexibleWidth * 0.175f);
        const float channelWidth = tableWidth - fixedWidth - dongleWidth;
        const std::array<float, 8> widths = {
            32.0f, dongleWidth, 56.0f, channelWidth,
            72.0f, 88.0f, 112.0f, actionWidth
        };
        state.layout.columns[0] = state.layout.table.left;
        for (std::size_t index = 0; index < widths.size(); ++index)
        {
            state.layout.columns[index + 1] = state.layout.columns[index] + widths[index];
        }

    }

    D2D1_RECT_F TableBodyViewport()
    {
        return D2D1::RectF(
            state.layout.table.left + state.layout.hairline,
            state.layout.tableBody.top,
            state.layout.table.right - state.layout.hairline,
            state.layout.table.bottom - state.layout.hairline);
    }

    float MaximumTableScrollOffset()
    {
        const float totalHeight = static_cast<float>(state.presentation.dongles.size())
            * state.layout.rowHeight;
        return std::max(0.0f, totalHeight - Height(TableBodyViewport()));
    }

    void ClampTableScrollOffset()
    {
        state.tableScrollOffset = std::clamp(
            state.tableScrollOffset,
            0.0f,
            MaximumTableScrollOffset());
    }

    int FirstVisibleTableRow()
    {
        if (state.layout.rowHeight <= 0.0f) return 0;
        return std::clamp(
            static_cast<int>(std::floor(
                state.tableScrollOffset / state.layout.rowHeight)),
            0,
            std::max(0, static_cast<int>(state.presentation.dongles.size()) - 1));
    }

    ScrollbarGeometry TableScrollbarGeometry()
    {
        ScrollbarGeometry geometry{};
        const D2D1_RECT_F viewport = TableBodyViewport();
        const float viewportHeight = std::max(1.0f, Height(viewport));
        const float totalHeight = static_cast<float>(state.presentation.dongles.size())
            * state.layout.rowHeight;
        geometry.scrollTravel = std::max(0.0f, totalHeight - viewportHeight);
        geometry.visible = geometry.scrollTravel > 0.0f;
        const float trackRight = viewport.right;
        geometry.track = D2D1::RectF(
            trackRight - 8.0f,
            viewport.top,
            trackRight,
            viewport.bottom);
        // Keep the painted thumb thin. Pointer input has a separate 12-DIP
        // strip, mostly outside the table so it does not cover row buttons.
        geometry.hitTrack = D2D1::RectF(
            state.layout.table.right - 4.0f,
            viewport.top,
            std::min(state.layout.width, state.layout.table.right + 8.0f),
            viewport.bottom);
        if (!geometry.visible) return geometry;
        const float trackHeight = Height(geometry.track);
        const float thumbHeight = std::min(
            trackHeight,
            std::max(28.0f, trackHeight * viewportHeight / totalHeight));
        geometry.thumbTravel = std::max(0.0f, trackHeight - thumbHeight);
        const float progress = geometry.scrollTravel <= 0.0f
            ? 0.0f
            : std::clamp(state.tableScrollOffset / geometry.scrollTravel, 0.0f, 1.0f);
        const float thumbTop = geometry.track.top + geometry.thumbTravel * progress;
        const float thumbWidth = state.layout.hairline * 2.0f;
        geometry.thumb = D2D1::RectF(
            geometry.track.right - thumbWidth,
            thumbTop,
            geometry.track.right,
            thumbTop + thumbHeight);
        geometry.hitThumb = D2D1::RectF(
            geometry.hitTrack.left, geometry.thumb.top,
            geometry.hitTrack.right, geometry.thumb.bottom);
        return geometry;
    }

    bool EnsureTableBottomClipResources()
    {
        if (!state.tableBottomClipLayer)
        {
            const HRESULT layerResult = state.target->CreateLayer(
                nullptr,
                state.tableBottomClipLayer.ReleaseAndGetAddressOf());
            if (FAILED(layerResult)) return false;
        }

        const float inset = state.layout.hairline;
        const D2D1_RECT_F innerRectangle = D2D1::RectF(
            state.layout.table.left + inset,
            state.layout.table.top + inset,
            state.layout.table.right - inset,
            state.layout.table.bottom - inset);
        const float innerRadius = std::max(
            0.0f,
            PanelCornerRadius() - inset);
        const auto differs = [](float first, float second)
        {
            return std::abs(first - second) > 0.0001f;
        };
        const bool geometryChanged = !state.tableInnerClipGeometry
            || differs(state.tableInnerClipRectangle.left, innerRectangle.left)
            || differs(state.tableInnerClipRectangle.top, innerRectangle.top)
            || differs(state.tableInnerClipRectangle.right, innerRectangle.right)
            || differs(state.tableInnerClipRectangle.bottom, innerRectangle.bottom)
            || differs(state.tableInnerClipRadius, innerRadius);
        if (!geometryChanged) return true;

        state.tableInnerClipGeometry.Reset();
        const HRESULT geometryResult =
            state.d2dFactory->CreateRoundedRectangleGeometry(
                D2D1::RoundedRect(
                    innerRectangle,
                    innerRadius,
                    innerRadius),
                state.tableInnerClipGeometry.ReleaseAndGetAddressOf());
        if (FAILED(geometryResult)) return false;
        state.tableInnerClipRectangle = innerRectangle;
        state.tableInnerClipRadius = innerRadius;
        return true;
    }

    bool EnsureTableCornerMaskResources()
    {
        const float radius = PanelCornerRadius();
        const float inset = std::clamp(
            state.layout.hairline,
            0.0f,
            radius - 0.01f);
        if (state.tableCornerMaskGeometry
            && state.tableOuterCornerMaskGeometry
            && state.tableCornerFrameGeometry
            && std::abs(state.tableCornerMaskInset - inset) < 0.0001f)
        {
            return true;
        }
        state.tableCornerMaskGeometry.Reset();
        state.tableOuterCornerMaskGeometry.Reset();
        state.tableCornerFrameGeometry.Reset();
        state.tableCornerMaskInset = -1.0f;
        const auto createCornerWedge = [&](float curveInset,
                                            ComPtr<ID2D1PathGeometry>& geometry)
        {
            HRESULT result = state.d2dFactory->CreatePathGeometry(
                geometry.ReleaseAndGetAddressOf());
            if (FAILED(result)) return result;
            ComPtr<ID2D1GeometrySink> sink;
            result = geometry->Open(&sink);
            if (FAILED(result)) return result;
            const float curveRadius = radius - curveInset;
            sink->BeginFigure(
                D2D1::Point2F(0.0f, 0.0f),
                D2D1_FIGURE_BEGIN_FILLED);
            sink->AddLine(D2D1::Point2F(0.0f, radius));
            sink->AddLine(D2D1::Point2F(radius, radius));
            sink->AddLine(D2D1::Point2F(radius, curveRadius));
            D2D1_ARC_SEGMENT arc{};
            arc.point = D2D1::Point2F(curveInset, 0.0f);
            arc.size = D2D1::SizeF(curveRadius, curveRadius);
            arc.rotationAngle = 0.0f;
            arc.sweepDirection = D2D1_SWEEP_DIRECTION_CLOCKWISE;
            arc.arcSize = D2D1_ARC_SIZE_SMALL;
            sink->AddArc(arc);
            sink->AddLine(D2D1::Point2F(0.0f, 0.0f));
            sink->EndFigure(D2D1_FIGURE_END_CLOSED);
            return sink->Close();
        };
        HRESULT hr = createCornerWedge(
            inset,
            state.tableCornerMaskGeometry);
        if (FAILED(hr)) return false;
        hr = createCornerWedge(
            0.0f,
            state.tableOuterCornerMaskGeometry);
        if (FAILED(hr)) return false;

        hr = state.d2dFactory->CreatePathGeometry(
            state.tableCornerFrameGeometry.ReleaseAndGetAddressOf());
        if (FAILED(hr)) return false;
        ComPtr<ID2D1GeometrySink> frameSink;
        hr = state.tableCornerFrameGeometry->Open(&frameSink);
        if (FAILED(hr)) return false;
        hr = state.tableCornerMaskGeometry->CombineWithGeometry(
            state.tableOuterCornerMaskGeometry.Get(),
            D2D1_COMBINE_MODE_EXCLUDE,
            nullptr,
            D2D1_DEFAULT_FLATTENING_TOLERANCE,
            frameSink.Get());
        if (FAILED(hr)) return false;
        hr = frameSink->Close();
        if (FAILED(hr)) return false;
        state.tableCornerMaskInset = inset;
        return true;
    }

    D2D1_RECT_F CellRect(std::size_t column, float top, float bottom)
    {
        return D2D1::RectF(
            state.layout.columns[column],
            top,
            state.layout.columns[column + 1],
            bottom);
    }

    D2D1_POINT_2F TransformThemeGlyphPoint(
        D2D1_POINT_2F center,
        float x,
        float y,
        float scale,
        float radians)
    {
        const float cosine = std::cos(radians);
        const float sine = std::sin(radians);
        return D2D1::Point2F(
            center.x + scale * (x * cosine - y * sine),
            center.y + scale * (x * sine + y * cosine));
    }

    ID2D1StrokeStyle* ThemeIconStrokeStyle()
    {
        if (!state.themeIconStrokeStyle && state.d2dFactory)
        {
            const D2D1_STROKE_STYLE_PROPERTIES properties =
                D2D1::StrokeStyleProperties(
                    D2D1_CAP_STYLE_ROUND,
                    D2D1_CAP_STYLE_ROUND,
                    D2D1_CAP_STYLE_ROUND,
                    D2D1_LINE_JOIN_ROUND,
                    10.0f,
                    D2D1_DASH_STYLE_SOLID,
                    0.0f);
            state.d2dFactory->CreateStrokeStyle(
                properties,
                nullptr,
                0,
                state.themeIconStrokeStyle.ReleaseAndGetAddressOf());
        }
        return state.themeIconStrokeStyle.Get();
    }

    void DrawSunThemeGlyph(
        D2D1_POINT_2F center,
        float scale,
        float rotationDegrees,
        float opacity)
    {
        if (opacity <= 0.001f) return;
        constexpr float Pi = 3.14159265358979323846f;
        constexpr float SvgScale = 16.0f / 24.0f;
        const float rotation = rotationDegrees * Pi / 180.0f;
        ID2D1RenderTarget* target = DrawingTarget();
        target->DrawEllipse(
            D2D1::Ellipse(
                center,
                4.0f * SvgScale * scale,
                4.0f * SvgScale * scale),
            Brush(CaptionInk, opacity),
            ThemeIconStrokeWidth * scale,
            ThemeIconStrokeStyle());
        constexpr std::array<std::array<float, 4>, 8> Rays = { {
            { 12.0f, 2.0f, 12.0f, 4.0f },
            { 12.0f, 20.0f, 12.0f, 22.0f },
            { 4.93f, 4.93f, 6.34f, 6.34f },
            { 17.66f, 17.66f, 19.07f, 19.07f },
            { 2.0f, 12.0f, 4.0f, 12.0f },
            { 20.0f, 12.0f, 22.0f, 12.0f },
            { 6.34f, 17.66f, 4.93f, 19.07f },
            { 19.07f, 4.93f, 17.66f, 6.34f },
        } };
        for (const auto& ray : Rays)
        {
            target->DrawLine(
                TransformThemeGlyphPoint(
                    center,
                    (ray[0] - 12.0f) * SvgScale,
                    (ray[1] - 12.0f) * SvgScale,
                    scale,
                    rotation),
                TransformThemeGlyphPoint(
                    center,
                    (ray[2] - 12.0f) * SvgScale,
                    (ray[3] - 12.0f) * SvgScale,
                    scale,
                    rotation),
                Brush(CaptionInk, opacity),
                ThemeIconStrokeWidth * scale,
                ThemeIconStrokeStyle());
        }
    }

    void DrawMoonThemeGlyph(
        D2D1_POINT_2F center,
        float scale,
        float rotationDegrees,
        float opacity)
    {
        if (opacity <= 0.001f) return;
        constexpr float Pi = 3.14159265358979323846f;
        constexpr float SvgScale = 16.0f / 24.0f;
        const float rotation = rotationDegrees * Pi / 180.0f;
        const auto point = [&](float x, float y)
        {
            return TransformThemeGlyphPoint(
                center,
                (x - 12.0f) * SvgScale,
                (y - 12.0f) * SvgScale,
                scale,
                rotation);
        };
        ComPtr<ID2D1PathGeometry> crescent;
        if (FAILED(state.d2dFactory->CreatePathGeometry(
                crescent.ReleaseAndGetAddressOf())))
        {
            return;
        }
        ComPtr<ID2D1GeometrySink> sink;
        if (FAILED(crescent->Open(sink.ReleaseAndGetAddressOf()))) return;
        sink->BeginFigure(
            point(20.985f, 12.486f),
            D2D1_FIGURE_BEGIN_HOLLOW);
        sink->AddArc(D2D1::ArcSegment(
            point(11.512f, 3.014f),
            D2D1::SizeF(
                9.0f * SvgScale * scale,
                9.0f * SvgScale * scale),
            rotationDegrees,
            D2D1_SWEEP_DIRECTION_CLOCKWISE,
            D2D1_ARC_SIZE_LARGE));
        sink->AddBezier(D2D1::BezierSegment(
            point(11.917f, 2.992f),
            point(12.129f, 3.474f),
            point(11.914f, 3.817f)));
        sink->AddArc(D2D1::ArcSegment(
            point(20.182f, 12.085f),
            D2D1::SizeF(
                6.0f * SvgScale * scale,
                6.0f * SvgScale * scale),
            rotationDegrees,
            D2D1_SWEEP_DIRECTION_COUNTER_CLOCKWISE,
            D2D1_ARC_SIZE_SMALL));
        sink->AddBezier(D2D1::BezierSegment(
            point(20.526f, 11.870f),
            point(21.007f, 12.081f),
            point(20.985f, 12.486f)));
        sink->EndFigure(D2D1_FIGURE_END_OPEN);
        if (SUCCEEDED(sink->Close()))
        {
            DrawingTarget()->DrawGeometry(
                crescent.Get(),
                Brush(CaptionInk, opacity),
                ThemeIconStrokeWidth * scale,
                ThemeIconStrokeStyle());
        }
    }

    void DrawThemeGlyph(const D2D1_RECT_F& rectangle)
    {
        const D2D1_POINT_2F center = D2D1::Point2F(
            (rectangle.left + rectangle.right) * 0.5f,
            (rectangle.top + rectangle.bottom) * 0.5f);
        const float dark = std::clamp(state.themeAnimation.value, 0.0f, 1.0f);
        // Match the reference interaction: the icon represents the theme the
        // button will switch to. Moon is visible in light mode; sun in dark.
        DrawMoonThemeGlyph(
            center,
            1.0f - 0.28f * dark,
            -35.0f * dark,
            1.0f - dark);
        DrawSunThemeGlyph(
            center,
            0.72f + 0.28f * dark,
            35.0f * (1.0f - dark),
            dark);
    }

    void DrawTitleBar()
    {
        const float top = (!IsZoomed(state.window) && state.customTitleBar)
            ? state.layout.hairline : 0.0f;
        const float bottom = top + LogicalTitleBarHeight;
        FillRect(D2D1::RectF(0.0f, top, state.layout.width, bottom), TitleBarSurface);
        DrawHairlineHorizontal(0.0f, state.layout.width, bottom - state.layout.hairline, LineStrong);

        if (state.icon)
        {
            const int topPixels = IsZoomed(state.window) ? 0 : 1;
            const int titleHeightPixels = ScaleLogical(
                static_cast<int>(LogicalTitleBarHeight), state.dpi);
            const int iconPixels = std::max(1, ScaleLogical(17, state.dpi));
            const int iconLeftPixels = ScaleLogical(8, state.dpi);
            const int iconTopPixels = topPixels
                + std::max(0, (titleHeightPixels - iconPixels) / 2);
            const D2D1_RECT_F destination = D2D1::RectF(
                ToDip(iconLeftPixels),
                ToDip(iconTopPixels),
                ToDip(iconLeftPixels + iconPixels),
                ToDip(iconTopPixels + iconPixels));
            DrawingTarget()->DrawBitmap(
                state.icon.Get(),
                destination,
                1.0f,
                D2D1_BITMAP_INTERPOLATION_MODE_LINEAR);
        }
        DrawTextBlock(
            WindowTitle,
            D2D1::RectF(
                33.0f,
                top,
                state.layout.width
                    - LogicalCaptionButtonWidth * 3.0f
                    - LogicalThemeButtonWidth,
                bottom),
            state.fonts.title.Get(),
            CaptionInk);

        const float closeLeft = state.layout.width - LogicalCaptionButtonWidth;
        const float maximizeLeft = closeLeft - LogicalCaptionButtonWidth;
        const float minimizeLeft = maximizeLeft - LogicalCaptionButtonWidth;
        const float themeLeft = minimizeLeft - LogicalThemeButtonWidth;
        const std::array<D2D1_RECT_F, 4> buttonRects = {
            D2D1::RectF(closeLeft, top, state.layout.width, bottom),
            D2D1::RectF(maximizeLeft, top, closeLeft, bottom),
            D2D1::RectF(minimizeLeft, top, maximizeLeft, bottom),
            D2D1::RectF(themeLeft, top, minimizeLeft, bottom)
        };
        for (int part = 0; part < 3; ++part)
        {
            if (state.hoveredCaptionPart == part
                && (state.pressedCaptionPart < 0 || state.pressedCaptionPart == part))
            {
                const bool pressed = state.pressedCaptionPart == part;
                if (part == 0)
                {
                    FillRect(
                        buttonRects[static_cast<std::size_t>(part)],
                        pressed ? 0xC50F1F : 0xE81123);
                }
                else
                {
                    FillRect(buttonRects[static_cast<std::size_t>(part)], CaptionInk, pressed ? 0.20f : 0.10f);
                }
            }
        }

        const D2D1_POINT_2F themeCenter = D2D1::Point2F(
            (themeLeft + minimizeLeft) * 0.5f,
            (top + bottom) * 0.5f);
        const bool themePressed = state.pressedCaptionPart == 3 && state.hoveredCaptionPart == 3;
        const bool themeHovered = state.pressedCaptionPart < 0 && state.hoveredCaptionPart == 3;
        if (themePressed || themeHovered)
        {
            DrawingTarget()->FillEllipse(
                D2D1::Ellipse(
                    themeCenter,
                    LogicalThemeButtonRadius,
                    LogicalThemeButtonRadius),
                Brush(CaptionInk, themePressed ? 0.14f : 0.08f));
        }

        const std::uint32_t closeColor = (state.hoveredCaptionPart == 0 && state.pressedCaptionPart <= 0)
            ? OnAccent : CaptionInk;
        const float centerY = top + LogicalTitleBarHeight * 0.5f;
        const float centerClose = closeLeft + LogicalCaptionButtonWidth * 0.5f;
        DrawingTarget()->DrawLine(
            D2D1::Point2F(centerClose - 4.0f, centerY - 4.0f),
            D2D1::Point2F(centerClose + 4.0f, centerY + 4.0f),
            Brush(closeColor), 1.0f);
        DrawingTarget()->DrawLine(
            D2D1::Point2F(centerClose + 4.0f, centerY - 4.0f),
            D2D1::Point2F(centerClose - 4.0f, centerY + 4.0f),
            Brush(closeColor), 1.0f);

        const float centerMax = maximizeLeft + LogicalCaptionButtonWidth * 0.5f;
        if (IsZoomed(state.window))
        {
            DrawingTarget()->DrawRectangle(
                D2D1::RectF(centerMax - 4.5f, centerY - 2.5f, centerMax + 3.5f, centerY + 5.5f),
                Brush(CaptionInk), 1.0f);
            DrawingTarget()->DrawLine(D2D1::Point2F(centerMax - 2.5f, centerY - 4.5f), D2D1::Point2F(centerMax + 5.5f, centerY - 4.5f), Brush(CaptionInk), 1.0f);
            DrawingTarget()->DrawLine(D2D1::Point2F(centerMax + 5.5f, centerY - 4.5f), D2D1::Point2F(centerMax + 5.5f, centerY + 3.5f), Brush(CaptionInk), 1.0f);
        }
        else
        {
            DrawingTarget()->DrawRectangle(
                D2D1::RectF(centerMax - 4.5f, centerY - 4.5f, centerMax + 4.5f, centerY + 4.5f),
                Brush(CaptionInk), 1.0f);
        }

        const float centerMin = minimizeLeft + LogicalCaptionButtonWidth * 0.5f;
        DrawingTarget()->DrawLine(
            D2D1::Point2F(centerMin - 4.5f, centerY + 0.5f),
            D2D1::Point2F(centerMin + 4.5f, centerY + 0.5f),
            Brush(CaptionInk), 1.0f);
        DrawThemeGlyph(buttonRects[3]);
    }

    void DrawDesignWindowFrame()
    {
        if (!state.customTitleBar || IsZoomed(state.window)) return;

        // Chrome keeps the native DWM resize frame on the sides and bottom,
        // but owns the top physical pixel.  Drawing it as part of the same
        // Direct2D frame as the caption avoids GDI/non-client races and keeps
        // caption-button hover from covering the line.
        const float line = state.layout.hairline;
        FillRect(
            D2D1::RectF(0.0f, 0.0f, state.layout.width, line),
            state.windowActive
                ? state.activeTopBorderColor
                : state.inactiveTopBorderColor);
    }

    void DrawToolbar()
    {
        DrawButton(
            state.layout.optimize,
            L"Optimize",
            true,
            Control::Optimize,
            -1,
            OptimizePending());
        DrawButton(
            state.layout.reset,
            L"Reset",
            false,
            Control::Reset,
            -1,
            IsPending(L"", {L"RESET_SELECTED"}));
        DrawButton(
            state.layout.bindAll,
            L"Pair all",
            true,
            Control::BindAll,
            -1,
            PairAllBusy());
        DrawButton(
            state.layout.unbindAll,
            L"Unpair all",
            false,
            Control::UnbindAll,
            -1,
            UnpairAllPending());

        FillRound(state.layout.stats, 9.0f, Surface);
        StrokeRound(state.layout.stats, 9.0f, LineStrong, state.layout.hairline);

        int catCount{};
        int pairedCat{};
        int stockCount{};
        int pairedStock{};
        for (const Dongle& source : state.presentation.dongles)
        {
            Dongle visualStorage;
            const Dongle& dongle = PresentedDongle(source, visualStorage);
            if (dongle.role == Role::Cat)
            {
                ++catCount;
                if (dongle.trackerConnected) ++pairedCat;
            }

            else
            {
                ++stockCount;
                if (dongle.trackerConnected) ++pairedStock;
            }
        }

        const std::array<std::wstring, 3> labels = { L"Dongles", L"CAT", L"STOCK" };
        const std::array<std::wstring, 3> values = {
            std::to_wstring(state.presentation.dongles.size()),
            std::to_wstring(pairedCat) + L"/" + std::to_wstring(catCount),
            std::to_wstring(pairedStock) + L"/" + std::to_wstring(stockCount)
        };
        const std::array<std::uint32_t, 3> labelBackground = {
            Surface, CatRoleSoft, StockRoleSoft
        };
        const std::array<std::uint32_t, 3> labelColor = {
            InkSoft, CatRoleText, StockRoleText
        };
        const float itemWidth = Width(state.layout.stats) / 3.0f;
        for (std::size_t index = 0; index < labels.size(); ++index)
        {
            const float left = state.layout.stats.left + itemWidth * static_cast<float>(index);
            const float right = left + itemWidth;
            if (index != 0)
            {
                DrawHairlineVertical(
                    left,
                    state.layout.stats.top + 11.0f,
                    state.layout.stats.bottom - 11.0f,
                    Line);
            }
            const float pillWidth = labels[index] == L"Dongles" ? 48.0f : (labels[index] == L"STOCK" ? 43.0f : 34.0f);
            const D2D1_RECT_F pill = D2D1::RectF(
                (left + right - pillWidth) * 0.5f,
                state.layout.stats.top + 6.0f,
                (left + right + pillWidth) * 0.5f,
                state.layout.stats.top + 21.0f);
            if (index != 0)
            {
                DrawRoleBadge(labels[index], pill, 5.0f, labelBackground[index], labelColor[index]);
            }
            else
            {
                DrawTextBlock(labels[index], pill, state.fonts.tiny.Get(), labelColor[index],
                    DWRITE_TEXT_ALIGNMENT_CENTER);
            }
            DrawTextBlock(
                values[index],
                D2D1::RectF(
                    left,
                    state.layout.stats.top + 22.0f,
                    right,
                    state.layout.stats.bottom - 5.0f),
                state.fonts.bodyMedium.Get(),
                Ink,
                DWRITE_TEXT_ALIGNMENT_CENTER);
        }
    }

    void DrawRolePill(Role role, const D2D1_RECT_F& cell)
    {
        const float width = role == Role::Stock ? 48.0f : 36.0f;
        const D2D1_RECT_F pill = D2D1::RectF(
            (cell.left + cell.right - width) * 0.5f,
            (cell.top + cell.bottom - 20.0f) * 0.5f,
            (cell.left + cell.right + width) * 0.5f,
            (cell.top + cell.bottom + 20.0f) * 0.5f);
        std::uint32_t background = CatRoleSoft;
        std::uint32_t foreground = CatRoleText;
        const wchar_t* text = L"CAT";

        if (role == Role::Stock)
        {
            background = StockRoleSoft;
            foreground = StockRoleText;
            text = L"STOCK";
        }
        DrawRoleBadge(text, pill, 4.0f, background, foreground);
    }

    #include "kotletka_coordinator_radio_dialog.inc"

    std::uint32_t StatusDotColor(const StatusVisual& status)
    {

        return status.inactive ? Blue : Success;
    }

    std::uint32_t AnimatedStatusDotColor(const Dongle& dongle)
    {
        const StatusVisual current = CurrentStatusVisual(dongle);
        if (!StatusValueAnimationActive(dongle))
        {
            return StatusDotColor(current);
        }
        const int progress = static_cast<int>(std::lround(
            ButtonBusyEase(StatusValueTransitionProgress(dongle))
                * 1000.0f));
        return BlendColors(
            StatusDotColor(current),
            StatusDotColor(dongle.previousStatus),
            progress,
            1000);
    }

    void DrawHeader()
    {
        const float top = state.layout.table.top;
        const float bottom = state.layout.tableBody.top;
        DrawTextBlock(
            L"Dongle",
            D2D1::RectF(state.layout.columns[0], top, state.layout.columns[2], bottom),
            state.fonts.title.Get(),
            InkSoft,
            DWRITE_TEXT_ALIGNMENT_CENTER);
        DrawTextBlock(L"Role", CellRect(2, top, bottom), state.fonts.title.Get(), InkSoft, DWRITE_TEXT_ALIGNMENT_CENTER);
        const float channelWidth = (state.layout.columns[4] - state.layout.columns[3]) / 7.0f;
        for (int index = 0; index < 7; ++index)
        {
            const float left = state.layout.columns[3] + channelWidth * static_cast<float>(index);
            DrawTextBlock(
                L"CH" + std::to_wstring(index + 1),
                D2D1::RectF(left, top, left + channelWidth, bottom),
                state.fonts.title.Get(),
                InkSoft,
                DWRITE_TEXT_ALIGNMENT_CENTER);
        }
        DrawTextBlock(L"SYNC", CellRect(4, top, bottom), state.fonts.title.Get(), InkSoft, DWRITE_TEXT_ALIGNMENT_CENTER);
        DrawTextBlock(L"USB", CellRect(5, top, bottom), state.fonts.title.Get(), InkSoft, DWRITE_TEXT_ALIGNMENT_CENTER);
        DrawTextBlock(L"Tracker", CellRect(6, top, bottom), state.fonts.title.Get(), InkSoft, DWRITE_TEXT_ALIGNMENT_CENTER);
        DrawTextBlock(L"Action", CellRect(7, top, bottom), state.fonts.title.Get(), InkSoft, DWRITE_TEXT_ALIGNMENT_CENTER);
        for (std::size_t column : { 2U, 3U, 4U, 5U, 6U, 7U })
        {
            DrawHairlineVertical(state.layout.columns[column], top + 12.0f, bottom - 12.0f, Line);
        }
        if (!state.presentation.dongles.empty())
        {
            DrawHairlineHorizontal(state.layout.table.left + state.layout.hairline,
                state.layout.table.right - state.layout.hairline,
                bottom - state.layout.hairline, Line);
        }
    }

    void DrawRowBackground(
        const Dongle& dongle,
        int modelIndex,
        float top,
        bool includeMotion)
    {
        const float bottom = top + state.layout.rowHeight;
        const bool selected = modelIndex == state.selectedRow;
        if (selected)
        {
            FillRect(
                D2D1::RectF(
                    state.layout.table.left,
                    top,
                    state.layout.table.right,
                    bottom),
                RowSelected);
        }
        else if (!state.dragging && modelIndex == state.hoveredRow)
        {
            FillRect(
                D2D1::RectF(
                    state.layout.table.left,
                    top,
                    state.layout.table.right,
                    bottom),
                RowHover);
        }
        if (includeMotion
            && dongle.motionVisibleIntensity > MotionIntensityEpsilon)
        {
            FillRect(
                D2D1::RectF(
                    state.layout.table.left,
                    top,
                    state.layout.table.right,
                    bottom),
                MotionBlue,
                MotionHighlightOpacity(dongle.motionVisibleIntensity));
        }
    }

    void DrawRow(
        const Dongle& dongle,
        int modelIndex,
        float top,
        bool includeMotion = true,
        bool drawBackground = true)
    {
        Dongle visualStorage;
        const Dongle& visual = PresentedDongle(dongle, visualStorage);
        const float bottom = top + state.layout.rowHeight;
        const bool selected = modelIndex == state.selectedRow;
        if (drawBackground)
        {
            DrawRowBackground(visual, modelIndex, top, includeMotion);
        }
        if (selected)
        {
            FillRect(
                D2D1::RectF(
                    state.layout.table.left,
                    top,
                    state.layout.table.left + 3.0f * state.layout.hairline,
                    bottom),
                Blue);
        }

        const D2D1_RECT_F statusCell = CellRect(0, top, bottom);
        const std::uint32_t dotColor = AnimatedStatusDotColor(visual);
        const D2D1_POINT_2F center = D2D1::Point2F(
            (statusCell.left + statusCell.right) * 0.5f,
            (top + bottom) * 0.5f);
        DrawingTarget()->FillEllipse(D2D1::Ellipse(center, 5.5f, 5.5f), Brush(dotColor));

        D2D1_RECT_F dongleCell = CellRect(1, top, bottom);
        dongleCell.left += 4.0f;
        DrawTextBlock(visual.id, dongleCell, state.fonts.bodyMedium.Get(), Ink);
        DrawRolePill(visual.role, CellRect(2, top, bottom));

        const float channelWidth = (state.layout.columns[4] - state.layout.columns[3]) / 7.0f;
        for (int index = 0; index < 7; ++index)
        {
            const Channel& channel = visual.channels[static_cast<std::size_t>(index)];
            const float left = state.layout.columns[3] + channelWidth * static_cast<float>(index);
            const float centerY = (top + bottom) * 0.5f;
            const D2D1_RECT_F frequencyRect = D2D1::RectF(left, centerY - 19.0f, left + channelWidth, centerY + 1.0f);
            const D2D1_RECT_F rssiRect = D2D1::RectF(left, centerY + 1.0f, left + channelWidth, centerY + 19.0f);
            DrawChannelFrequencyValue(
                channel,
                frequencyRect,
                state.fonts.channel.Get());
            DrawRssiValue(channel, rssiRect);
        }

        DrawSyncValue(visual, CellRect(4, top, bottom));
        DrawTextBlock(visual.usb, CellRect(5, top, bottom), state.fonts.title.Get(), InkSoft, DWRITE_TEXT_ALIGNMENT_CENTER);
        D2D1_RECT_F trackerBlock = CellRect(6, top, bottom);
        const float trackerWidth = 84.0f;
        trackerBlock.left =
            (trackerBlock.left + trackerBlock.right - trackerWidth) * 0.5f;
        trackerBlock.right = trackerBlock.left + trackerWidth;
        DrawTrackerValue(
            visual,
            trackerBlock,
            state.fonts.title.Get(),
            visual.trackerIdentityFailed ? WarningText : InkSoft);

        const D2D1_RECT_F actionCell = CellRect(7, top, bottom);
        {
            const bool bind = !visual.trackerConnected;
            const std::wstring action = RowActionLabel(visual);
            const bool connectionTransition =
                TrackerConnectionAnimationActive(visual);
            const bool previousBind = visual.previousTracker.empty();
            const std::wstring previousAction = previousBind
                ? L"Pair"
                : L"Unpair";
            const D2D1_RECT_F button = D2D1::RectF(
                (actionCell.left + actionCell.right - 88.0f) * 0.5f,
                (top + bottom - 30.0f) * 0.5f,
                (actionCell.left + actionCell.right + 88.0f) * 0.5f,
                (top + bottom + 30.0f) * 0.5f);
            DrawButton(
                button,
                action,
                bind,
                Control::RowAction,
                modelIndex,
                RowActionBusy(visual),
                connectionTransition ? &previousAction : nullptr,
                previousBind);
        }
    }

    void MixSignature(std::size_t& signature, std::size_t value)
    {
        signature ^= value + 0x9E3779B97F4A7C15ULL
            + (signature << 6U) + (signature >> 2U);
    }

    void MixText(std::size_t& signature, const std::wstring& value)
    {
        MixSignature(signature, std::hash<std::wstring>{}(value));
    }

    std::size_t RowBitmapSignature(const Dongle& dongle, int modelIndex)
    {
        std::size_t signature = 0x524F5742U;
        MixSignature(signature, DarkThemeEnabled() ? 1U : 0U);
        MixText(signature, dongle.id);
        MixSignature(signature, static_cast<std::size_t>(dongle.role));
        for (const Channel& channel : dongle.channels)
        {
            MixText(signature, channel.frequency);
            MixSignature(signature, static_cast<std::size_t>(channel.rssi));
            MixSignature(signature, channel.hasRssi ? 1U : 0U);
        }
        MixText(signature, dongle.sync);
        MixText(signature, dongle.usb);
        MixText(signature, dongle.tracker);
        MixSignature(signature, dongle.trackerIdentityFailed ? 1U : 0U);
        MixSignature(signature, dongle.pairing ? 1U : 0U);
        MixSignature(signature, dongle.inactive ? 1U : 0U);
        MixSignature(signature, dongle.pairing ? 1U : 0U);
        MixSignature(signature, RowActionBusy(dongle) ? 1U : 0U);
        const bool selected = modelIndex == state.selectedRow;
        const bool hovered = !selected
            && !state.dragging
            && modelIndex == state.hoveredRow;
        MixSignature(signature, selected ? 1U : 0U);
        MixSignature(signature, hovered ? 1U : 0U);
        MixSignature(
            signature,
            Matches(state.hoveredControl, Control::RowAction, modelIndex) ? 1U : 0U);
        MixSignature(
            signature,
            state.pressedInside
                && Matches(state.pressedControl, Control::RowAction, modelIndex) ? 1U : 0U);
        MixSignature(signature, state.dpi);
        MixSignature(
            signature,
            static_cast<std::size_t>(std::llround(
                Width(state.layout.table) * 1024.0f)));
        for (float column : state.layout.columns)
        {
            MixSignature(
                signature,
                static_cast<std::size_t>(std::llround(column * 1024.0f)));
        }
        return signature;
    }

    RowBitmapCache* FindRowBitmapCache(const std::wstring& key)
    {
        const auto found = state.rowBitmapCache.find(key);
        return found == state.rowBitmapCache.end() ? nullptr : &found->second;
    }

    void PruneRowBitmapCache()
    {
        if (state.rowBitmapCache.empty()) return;
        std::unordered_set<std::wstring> activeKeys;
        activeKeys.reserve(state.presentation.dongles.size());
        for (const Dongle& dongle : state.presentation.dongles)
        {
            activeKeys.insert(VisualDongleKey(dongle));
        }
        for (auto cached = state.rowBitmapCache.begin(); cached != state.rowBitmapCache.end();)
        {
            if (activeKeys.find(cached->first) == activeKeys.end())
            {
                cached = state.rowBitmapCache.erase(cached);
            }
            else
            {
                ++cached;
            }
        }
    }

    HRESULT EnsureRowBitmapCache(const Dongle& dongle, int modelIndex)
    {
        const std::wstring& key = VisualDongleKey(dongle);
        auto cachedIterator = state.rowBitmapCache.try_emplace(key).first;
        RowBitmapCache* cached = &cachedIterator->second;

        const std::size_t signature = RowBitmapSignature(dongle, modelIndex);
        if (cached->bitmap && cached->signature == signature) return S_OK;

        const D2D1_SIZE_F desiredSize = D2D1::SizeF(
            Width(state.layout.table),
            state.layout.rowHeight);
        // Drag/reorder rows use the proven opaque cache. A transparent cache
        // is not reliable with DirectWrite/ClearType on every HWND target and
        // can produce an entirely transparent table.
        const D2D1_PIXEL_FORMAT pixelFormat = state.target->GetPixelFormat();
        ComPtr<ID2D1BitmapRenderTarget> bitmapTarget;
        HRESULT hr = state.target->CreateCompatibleRenderTarget(
            &desiredSize,
            nullptr,
            &pixelFormat,
            D2D1_COMPATIBLE_RENDER_TARGET_OPTIONS_NONE,
            bitmapTarget.ReleaseAndGetAddressOf());
        if (FAILED(hr)) return hr;

        bitmapTarget->SetDpi(
            static_cast<float>(state.dpi),
            static_cast<float>(state.dpi));
        bitmapTarget->SetTextAntialiasMode(D2D1_TEXT_ANTIALIAS_MODE_CLEARTYPE);
        ComPtr<ID2D1SolidColorBrush> bitmapBrush;
        hr = bitmapTarget->CreateSolidColorBrush(
            Color(Ink),
            bitmapBrush.ReleaseAndGetAddressOf());
        if (FAILED(hr)) return hr;
        state.drawingTargetOverride = bitmapTarget.Get();
        state.drawingBrushOverride = bitmapBrush.Get();
        bitmapTarget->BeginDraw();
        bitmapTarget->Clear(Color(Surface));
        bitmapTarget->SetTransform(D2D1::Matrix3x2F::Translation(
            -state.layout.table.left,
            0.0f));
        DrawRow(dongle, modelIndex, 0.0f, false, true);
        hr = bitmapTarget->EndDraw();
        state.drawingTargetOverride = nullptr;
        state.drawingBrushOverride = nullptr;
        if (FAILED(hr)) return hr;

        ComPtr<ID2D1Bitmap> bitmap;
        hr = bitmapTarget->GetBitmap(bitmap.ReleaseAndGetAddressOf());
        if (FAILED(hr)) return hr;
        cached->bitmap = std::move(bitmap);
        cached->signature = signature;
#if defined(KOTLETKA_ENABLE_TEST_HOOKS)
        ++state.rowBitmapBuildCount;
#endif
        return S_OK;
    }

    HRESULT PrepareRowBitmapCache()
    {
        for (int index = 0; index < static_cast<int>(state.presentation.dongles.size()); ++index)
        {
            const HRESULT hr = EnsureRowBitmapCache(
                state.presentation.dongles[static_cast<std::size_t>(index)],
                index);
            if (FAILED(hr)) return hr;
        }
        return S_OK;
    }

    bool DrawCachedRow(const Dongle& dongle, float top)
    {
        RowBitmapCache* cached = FindRowBitmapCache(VisualDongleKey(dongle));
        if (cached == nullptr || !cached->bitmap) return false;
        DrawingTarget()->DrawBitmap(
            cached->bitmap.Get(),
            D2D1::RectF(
                state.layout.table.left,
                top,
                state.layout.table.right,
                top + state.layout.rowHeight),
            1.0f,
            D2D1_BITMAP_INTERPOLATION_MODE_LINEAR);
#if defined(KOTLETKA_ENABLE_TEST_HOOKS)
        ++state.rowBitmapDrawCount;
#endif
        return true;
    }

    void DrawTableBase()
    {
        // The panel renderer owns the complete one-physical-pixel frame.  Its
        // stronger neutral color clearly separates the white table surface
        // from Canvas, while the internal grid remains the quieter Line color.
        // Rows are clipped to the inner rectangle; the lower corner wedges
        // restore the same filled-ring geometry after row painting.
        DrawPanel(state.layout.table, LineStrong);
        DrawingTarget()->PushAxisAlignedClip(
            state.layout.table,
            D2D1_ANTIALIAS_MODE_PER_PRIMITIVE);
        DrawHeader();
        DrawingTarget()->PopAxisAlignedClip();
    }

    void DrawTableRows(
        bool useCachedRows,
        double animationNow = -1.0)
    {
        const D2D1_RECT_F viewport = TableBodyViewport();
        ID2D1RenderTarget* const target = DrawingTarget();
        target->PushAxisAlignedClip(
            viewport,
            D2D1_ANTIALIAS_MODE_PER_PRIMITIVE);
        const int count = static_cast<int>(state.presentation.dongles.size());
        const int first = FirstVisibleTableRow();
        const float firstTop = viewport.top
            - (state.tableScrollOffset
                - static_cast<float>(first) * state.layout.rowHeight);
        const int rowsInViewport = std::max(
            1,
            static_cast<int>(std::ceil(
                (viewport.bottom - firstTop) / state.layout.rowHeight)));
        const int last = std::min(count, first + rowsInViewport);
        if (animationNow < 0.0)
        {
            animationNow = AdvanceRowAnimationClock(AnimationTimeSeconds());
        }
        const bool animatingRows = !state.rowAnimations.empty();
        // A moved row can temporarily be drawn several slots away from its
        // final model index. Culling solely by that final index made an edge
        // row disappear and reappear during a long reorder. The bitmap cache
        // keeps drawing all animated rows inexpensive; the viewport clip still
        // limits actual rasterization.
        const int drawFirst = animatingRows ? 0 : first;
        const int drawLast = animatingRows ? count : last;
        // Match the Web list exactly: reordering changes the selected row's
        // layout slot and FLIP animates every affected row from its previous
        // slot. The selected row is only painted last for z-order; it is not
        // detached from the list and chased after the raw pointer.
        for (int pass = 0; pass < 2; ++pass)
        {
            for (int index = drawFirst; index < drawLast; ++index)
            {
                const bool selected = index == state.selectedRow;
                if ((pass == 0 && selected) || (pass == 1 && !selected)) continue;
                const Dongle& dongle = state.presentation.dongles[static_cast<std::size_t>(index)];
                const float top = firstTop
                    + static_cast<float>(index - first) * state.layout.rowHeight
                    + RowAnimationOffset(dongle, animationNow);
                if (!useCachedRows || !DrawCachedRow(dongle, top))
                {
                    DrawRow(dongle, index, top);
                }
            }
        }

        // Separators belong to the table chrome, not to an individual row.
        // Painting them once after both background passes keeps selection and
        // hover fills from covering alternating one-pixel lines.
        for (int index = drawFirst; index < drawLast; ++index)
        {
            if (index == count - 1) continue;
            const Dongle& dongle = state.presentation.dongles[static_cast<std::size_t>(index)];
            const float bottom = firstTop
                + static_cast<float>(index - first + 1) * state.layout.rowHeight
                + RowAnimationOffset(dongle, animationNow);
            // The viewport can end on a row even when more dongles follow.
            // At that edge the outer table frame replaces the separator;
            // half a physical pixel tolerates subpixel animation/rounding.
            if (bottom >= viewport.bottom - state.layout.hairline * 0.5f) continue;
            DrawHairlineHorizontal(
                state.layout.table.left,
                state.layout.table.right,
                bottom - state.layout.hairline,
                Line);
        }
        const ScrollbarGeometry scrollbar = TableScrollbarGeometry();
        if (scrollbar.visible)
        {
            const float radius = Width(scrollbar.thumb) * 0.5f;
            D2D1_RECT_F paint = scrollbar.thumb;
            // Move the rounded cap outside the viewport at either endpoint.
            // The existing clip gives a flush edge without an alpha-overdraw
            // patch that would darken the translucent light-theme thumb.
            if (paint.top <= scrollbar.track.top) paint.top -= radius;
            if (paint.bottom >= scrollbar.track.bottom) paint.bottom += radius;
            DrawScrollbarThumb(paint, radius,
                Matches(state.hoveredControl, Control::ScrollbarThumb)
                    && state.pressedControl.control == Control::None,
                state.scrollbarDragging);
        }
        target->PopAxisAlignedClip();
    }

    void MaskTableBottomCorners(float offsetX = 0.0f, float offsetY = 0.0f)
    {
        if (!EnsureTableCornerMaskResources()) return;

        ID2D1RenderTarget* const target = DrawingTarget();
        D2D1_MATRIX_3X2_F previousTransform{};
        target->GetTransform(&previousTransform);
        const D2D1_ANTIALIAS_MODE previousAntialiasMode =
            target->GetAntialiasMode();
        // Clear outside the exact outer arc and paint the composed
        // outer-minus-inner frame with the same antialiasing mode. Mixing an
        // aliased cleanup mask with an antialiased frame left fully cleared
        // Canvas pixels under partially covered frame pixels at fractional
        // DPI, which appeared as a light hook between the selected row and
        // the border.
        const float radius = PanelCornerRadius();
        target->SetTransform(D2D1::Matrix3x2F::Translation(
            state.layout.table.left + offsetX,
            state.layout.table.bottom - radius + offsetY));
        target->SetAntialiasMode(D2D1_ANTIALIAS_MODE_PER_PRIMITIVE);
        target->FillGeometry(
            state.tableOuterCornerMaskGeometry.Get(),
            Brush(Canvas));
        target->FillGeometry(
            state.tableCornerFrameGeometry.Get(),
            Brush(LineStrong));
        target->SetTransform(D2D1::Matrix3x2F(
            -1.0f,
            0.0f,
            0.0f,
            1.0f,
            state.layout.table.right + offsetX,
            state.layout.table.bottom - radius + offsetY));
        target->SetAntialiasMode(D2D1_ANTIALIAS_MODE_PER_PRIMITIVE);
        target->FillGeometry(
            state.tableOuterCornerMaskGeometry.Get(),
            Brush(Canvas));
        target->FillGeometry(
            state.tableCornerFrameGeometry.Get(),
            Brush(LineStrong));
        target->SetTransform(previousTransform);
        target->SetAntialiasMode(previousAntialiasMode);
    }

    void DrawTable(bool useCachedRows = false, bool drawBase = true)
    {
        if (drawBase) DrawTableBase();
        if (state.presentation.dongles.empty()) return;

        ID2D1RenderTarget* const target = DrawingTarget();
        const D2D1_RECT_F viewport = TableBodyViewport();
        const float cornerBandTop = std::max(
            viewport.top,
            state.layout.table.bottom - PanelCornerRadius());
        const double animationNow = AdvanceRowAnimationClock(
            AnimationTimeSeconds());
        if (EnsureTableBottomClipResources())
        {
            // Most of the table keeps the inexpensive rectangular clip. Only
            // the narrow lower corner band uses a geometric layer, so row
            // pixels are composited directly against the panel's inner
            // rounded surface instead of being erased and reconstructed by
            // two independently antialiased masks.
            target->PushAxisAlignedClip(
                D2D1::RectF(
                    viewport.left,
                    viewport.top,
                    viewport.right,
                    cornerBandTop),
                D2D1_ANTIALIAS_MODE_ALIASED);
            DrawTableRows(useCachedRows, animationNow);
            target->PopAxisAlignedClip();

            target->PushLayer(
                D2D1::LayerParameters(
                    D2D1::RectF(
                        viewport.left,
                        cornerBandTop,
                        viewport.right,
                        viewport.bottom),
                    state.tableInnerClipGeometry.Get(),
                    D2D1_ANTIALIAS_MODE_PER_PRIMITIVE,
                    D2D1::Matrix3x2F::Identity(),
                    1.0f,
                    nullptr,
                    D2D1_LAYER_OPTIONS_INITIALIZE_FOR_CLEARTYPE),
                state.tableBottomClipLayer.Get());
            DrawTableRows(useCachedRows, animationNow);
            target->PopLayer();
        }
        else
        {
            // Resource allocation failure must not blank the table. The
            // rectangular row path is the safe fallback for this frame.
            DrawTableRows(useCachedRows, animationNow);
        }

        // The first selected row used to antialias over the header separator
        // at a fractional-DIP origin, making its first two physical pixels
        // look darker.  Table chrome is authoritative and is painted last.
        DrawHairlineHorizontal(
            state.layout.table.left + state.layout.hairline,
            state.layout.table.right - state.layout.hairline,
            state.layout.tableBody.top - state.layout.hairline,
            Line);

    }

    void ReleaseDragOverlayResources()
    {
        if (state.dragOverlayD2dContext)
        {
            state.dragOverlayD2dContext->SetTarget(nullptr);
        }
        state.dragOverlayTargetBitmap.Reset();
        state.dragOverlayBrush.Reset();
        state.dragOverlayButtonCorners = {};
        if (state.dragOverlayFrameLatencyWaitableObject != nullptr)
        {
            CloseHandle(state.dragOverlayFrameLatencyWaitableObject);
            state.dragOverlayFrameLatencyWaitableObject = nullptr;
        }
        state.dragOverlaySwapChain.Reset();
        state.dragOverlayD2dContext.Reset();
        state.dragOverlayD2dDevice.Reset();
        state.dragOverlayD3dContext.Reset();
        state.dragOverlayD3dDevice.Reset();
        state.dragOverlayPixelWidth = 0;
        state.dragOverlayPixelHeight = 0;
        state.dragOverlayActive = false;
    }

    HRESULT BindDragOverlayBackBuffer()
    {
        if (!state.dragOverlaySwapChain || !state.dragOverlayD2dContext)
        {
            return E_UNEXPECTED;
        }
        state.dragOverlayD2dContext->SetTarget(nullptr);
        state.dragOverlayTargetBitmap.Reset();
        ComPtr<IDXGISurface> surface;
        HRESULT result = state.dragOverlaySwapChain->GetBuffer(
            0,
            IID_PPV_ARGS(surface.ReleaseAndGetAddressOf()));
        if (FAILED(result)) return result;
        const D2D1_BITMAP_PROPERTIES1 properties = D2D1::BitmapProperties1(
            D2D1_BITMAP_OPTIONS_TARGET | D2D1_BITMAP_OPTIONS_CANNOT_DRAW,
            D2D1::PixelFormat(
                DXGI_FORMAT_B8G8R8A8_UNORM,
                D2D1_ALPHA_MODE_IGNORE),
            static_cast<float>(state.dpi),
            static_cast<float>(state.dpi));
        result = state.dragOverlayD2dContext->CreateBitmapFromDxgiSurface(
            surface.Get(),
            &properties,
            state.dragOverlayTargetBitmap.ReleaseAndGetAddressOf());
        if (FAILED(result)) return result;
        state.dragOverlayD2dContext->SetTarget(
            state.dragOverlayTargetBitmap.Get());
        state.dragOverlayD2dContext->SetDpi(
            static_cast<float>(state.dpi),
            static_cast<float>(state.dpi));
        state.dragOverlayD2dContext->SetTextAntialiasMode(
            D2D1_TEXT_ANTIALIAS_MODE_CLEARTYPE);
        return S_OK;
    }

    HRESULT CreateDragOverlayResources(UINT width, UINT height)
    {
        if (!IsWindow(state.dragOverlayWindow))
        {
            return HRESULT_FROM_WIN32(ERROR_INVALID_WINDOW_HANDLE);
        }
        constexpr UINT deviceFlags = D3D11_CREATE_DEVICE_BGRA_SUPPORT;
        HRESULT result = D3D11CreateDevice(
            nullptr,
            D3D_DRIVER_TYPE_HARDWARE,
            nullptr,
            deviceFlags,
            nullptr,
            0,
            D3D11_SDK_VERSION,
            state.dragOverlayD3dDevice.ReleaseAndGetAddressOf(),
            nullptr,
            state.dragOverlayD3dContext.ReleaseAndGetAddressOf());
        if (FAILED(result)) return result;

        ComPtr<IDXGIDevice> dxgiDevice;
        result = state.dragOverlayD3dDevice.As(&dxgiDevice);
        if (FAILED(result)) return result;
        result = state.d2dFactory->CreateDevice(
            dxgiDevice.Get(),
            state.dragOverlayD2dDevice.ReleaseAndGetAddressOf());
        if (FAILED(result)) return result;
        result = state.dragOverlayD2dDevice->CreateDeviceContext(
            D2D1_DEVICE_CONTEXT_OPTIONS_NONE,
            state.dragOverlayD2dContext.ReleaseAndGetAddressOf());
        if (FAILED(result)) return result;

        ComPtr<IDXGIAdapter> adapter;
        result = dxgiDevice->GetAdapter(adapter.ReleaseAndGetAddressOf());
        if (FAILED(result)) return result;
        ComPtr<IDXGIFactory2> factory;
        result = adapter->GetParent(
            IID_PPV_ARGS(factory.ReleaseAndGetAddressOf()));
        if (FAILED(result)) return result;

        DXGI_SWAP_CHAIN_DESC1 description{};
        description.Width = std::max<UINT>(1, width);
        description.Height = std::max<UINT>(1, height);
        description.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
        description.SampleDesc.Count = 1;
        description.BufferUsage = DXGI_USAGE_RENDER_TARGET_OUTPUT;
        description.BufferCount = 2;
        description.Scaling = DXGI_SCALING_STRETCH;
        description.SwapEffect = DXGI_SWAP_EFFECT_FLIP_SEQUENTIAL;
        description.AlphaMode = DXGI_ALPHA_MODE_IGNORE;
        description.Flags = DXGI_SWAP_CHAIN_FLAG_FRAME_LATENCY_WAITABLE_OBJECT;
        ComPtr<IDXGISwapChain1> swapChain;
        result = factory->CreateSwapChainForHwnd(
            state.dragOverlayD3dDevice.Get(),
            state.dragOverlayWindow,
            &description,
            nullptr,
            nullptr,
            swapChain.ReleaseAndGetAddressOf());
        if (FAILED(result)) return result;
        result = swapChain.As(&state.dragOverlaySwapChain);
        if (FAILED(result)) return result;
        result = state.dragOverlaySwapChain->SetMaximumFrameLatency(1);
        if (FAILED(result)) return result;
        state.dragOverlayFrameLatencyWaitableObject =
            state.dragOverlaySwapChain->GetFrameLatencyWaitableObject();
        if (state.dragOverlayFrameLatencyWaitableObject == nullptr)
        {
            return HRESULT_FROM_WIN32(ERROR_INVALID_HANDLE);
        }
        result = BindDragOverlayBackBuffer();
        if (FAILED(result)) return result;
        result = state.dragOverlayD2dContext->CreateSolidColorBrush(
            Color(Ink),
            state.dragOverlayBrush.ReleaseAndGetAddressOf());
        if (FAILED(result)) return result;
        state.dragOverlayPixelWidth = width;
        state.dragOverlayPixelHeight = height;
        state.dragOverlayActive = true;
        return S_OK;
    }

    HRESULT EnsureDragOverlayResources(UINT width, UINT height)
    {
        if (!state.dragOverlaySwapChain)
        {
            return CreateDragOverlayResources(width, height);
        }
        if (state.dragOverlayPixelWidth == width
            && state.dragOverlayPixelHeight == height)
        {
            return S_OK;
        }
        state.dragOverlayD2dContext->SetTarget(nullptr);
        state.dragOverlayTargetBitmap.Reset();
        HRESULT result = state.dragOverlaySwapChain->ResizeBuffers(
            0,
            std::max<UINT>(1, width),
            std::max<UINT>(1, height),
            DXGI_FORMAT_UNKNOWN,
            DXGI_SWAP_CHAIN_FLAG_FRAME_LATENCY_WAITABLE_OBJECT);
        if (FAILED(result)) return result;
        result = BindDragOverlayBackBuffer();
        if (FAILED(result)) return result;
        state.dragOverlayPixelWidth = width;
        state.dragOverlayPixelHeight = height;
        return S_OK;
    }

    void HideDragOverlay()
    {
        if (state.dragOverlayVisible && IsWindow(state.dragOverlayWindow))
        {
            ShowWindow(state.dragOverlayWindow, SW_HIDE);
        }
        state.dragOverlayVisible = false;
    }

    HRESULT RenderDragOverlayFrame()
    {
        if (!state.dragOverlayRequested
            || state.dragOverlaySuppressed
            || !IsWindow(state.dragOverlayWindow))
        {
            return S_FALSE;
        }
        const D2D1_RECT_F viewport = TableBodyViewport();
        const float scale = static_cast<float>(state.dpi) / 96.0f;
        const int left = static_cast<int>(std::lround(viewport.left * scale));
        const int top = static_cast<int>(std::lround(viewport.top * scale));
        const int right = static_cast<int>(std::lround(viewport.right * scale));
        const int bottom = static_cast<int>(std::lround(viewport.bottom * scale));
        const UINT width = static_cast<UINT>(std::max(1, right - left));
        const UINT height = static_cast<UINT>(std::max(1, bottom - top));
        SetWindowPos(
            state.dragOverlayWindow,
            HWND_TOP,
            left,
            top,
            static_cast<int>(width),
            static_cast<int>(height),
            SWP_NOACTIVATE | SWP_NOCOPYBITS);

        HRESULT result = EnsureDragOverlayResources(width, height);
        if (FAILED(result)) return result;
        state.dragOverlayD2dContext->BeginDraw();
        state.dragOverlayD2dContext->SetTransform(
            D2D1::Matrix3x2F::Translation(-viewport.left, -viewport.top));
        state.dragOverlayD2dContext->Clear(Color(Surface));
        state.drawingTargetOverride = state.dragOverlayD2dContext.Get();
        state.drawingBrushOverride = state.dragOverlayBrush.Get();

        DrawTableRows(false);
        MaskTableBottomCorners(-viewport.left, -viewport.top);
        state.drawingTargetOverride = nullptr;
        state.drawingBrushOverride = nullptr;
        state.dragOverlayD2dContext->SetTransform(
            D2D1::Matrix3x2F::Identity());
        result = state.dragOverlayD2dContext->EndDraw();
        if (FAILED(result)) return result;
        result = state.dragOverlaySwapChain->Present(0, 0);
        if (FAILED(result)) return result;
        if (!state.dragOverlayVisible)
        {
            ShowWindow(state.dragOverlayWindow, SW_SHOWNOACTIVATE);
            SetWindowPos(
                state.dragOverlayWindow,
                HWND_TOP,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE);
            state.dragOverlayVisible = true;
        }
        return S_OK;
    }

    bool PresentDragOverlayFrame()
    {
        if (!state.dragOverlayRequested || state.dragOverlaySuppressed)
        {
            return false;
        }
        const HRESULT result = RenderDragOverlayFrame();
        if (SUCCEEDED(result) && result != S_FALSE) return true;
        if (FAILED(result))
        {
            state.dragOverlayLastHresult = result;
            state.dragOverlaySuppressed = true;
            HideDragOverlay();
            ReleaseDragOverlayResources();
            Audit(
                L"render.drag_overlay_fallback",
                { { L"hresult", std::to_wstring(
                    static_cast<long long>(result)) } });
        }
        return false;
    }

    void MixRectangle(std::size_t& signature, const D2D1_RECT_F& rectangle)
    {
        for (float value : {
                 rectangle.left,
                 rectangle.top,
                 rectangle.right,
                 rectangle.bottom })
        {
            MixSignature(
                signature,
                static_cast<std::size_t>(std::llround(value * 1024.0f)));
        }
    }

    void MixHit(std::size_t& signature, const HitResult& hit)
    {
        MixSignature(signature, static_cast<std::size_t>(hit.control));
        MixSignature(signature, static_cast<std::size_t>(hit.row + 1));
        MixSignature(signature, static_cast<std::size_t>(hit.item + 1));
    }

    std::size_t TitleRegionSignature()
    {
        std::size_t signature = 0x5449544CU;
        MixSignature(signature, DarkThemeEnabled() ? 1U : 0U);
        MixSignature(signature, state.dpi);
        MixSignature(signature, state.windowActive ? 1U : 0U);
        MixSignature(signature, static_cast<std::size_t>(state.hoveredCaptionPart + 1));
        MixSignature(signature, static_cast<std::size_t>(state.pressedCaptionPart + 1));
        MixSignature(signature, IsZoomed(state.window) ? 1U : 0U);
        MixSignature(signature, state.activeTopBorderColor);
        MixSignature(signature, state.inactiveTopBorderColor);
        MixSignature(
            signature,
            static_cast<std::size_t>(std::llround(state.layout.width * 1024.0f)));
        return signature;
    }

    std::size_t ToolbarRegionSignature()
    {
        std::size_t signature = 0x544F4F4CU;
        MixSignature(signature, DarkThemeEnabled() ? 1U : 0U);
        MixSignature(signature, state.dpi);
        MixSignature(
            signature,
            static_cast<std::size_t>(PresentedSyncAggregate()));
        MixSignature(signature, AnyPairingInProgress() ? 1U : 0U);
        MixSignature(signature, HopPlanButtonPrimary() ? 1U : 0U);
        MixHit(signature, state.hoveredControl);
        MixHit(signature, state.pressedControl);
        MixSignature(signature, state.pressedInside ? 1U : 0U);
        for (const D2D1_RECT_F& rectangle : {
                 state.layout.optimize,
                 state.layout.reset,
                 state.layout.stats,
                 state.layout.bindAll,
                 state.layout.unbindAll })
        {
            MixRectangle(signature, rectangle);
        }
        std::size_t catCount{};
        std::size_t pairedCat{};
        std::size_t stockCount{};
        std::size_t pairedStock{};
        for (const Dongle& source : state.presentation.dongles)
        {
            Dongle visualStorage;
            const Dongle& dongle = PresentedDongle(source, visualStorage);
            if (dongle.role == Role::Cat)
            {
                ++catCount;
                if (dongle.trackerConnected) ++pairedCat;
            }

            else
            {
                ++stockCount;
                if (dongle.trackerConnected) ++pairedStock;
            }
        }
        for (std::size_t value : {
                 state.presentation.dongles.size(),
                 catCount,
                 pairedCat,
                 stockCount,
                 pairedStock })
        {
            MixSignature(signature, value);
        }
        return signature;
    }

    std::size_t TableBaseRegionSignature()
    {
        std::size_t signature = 0x5441424CU;
        MixSignature(signature, DarkThemeEnabled() ? 1U : 0U);
        MixSignature(signature, state.dpi);
        MixRectangle(signature, state.layout.table);
        for (float column : state.layout.columns)
        {
            MixSignature(
                signature,
                static_cast<std::size_t>(std::llround(column * 1024.0f)));
        }
        return signature;
    }

    std::size_t MotionChromeSignature()
    {
        std::size_t signature = 0x4348524FU;
        MixSignature(signature, TitleRegionSignature());
        MixSignature(signature, ToolbarRegionSignature());
        MixSignature(signature, TableBaseRegionSignature());
        MixSignature(
            signature,
            static_cast<std::size_t>(std::llround(
                state.layout.height * 1024.0f)));
        return signature;
    }

    HRESULT PrepareMotionChromeCache()
    {
        const std::size_t signature = MotionChromeSignature();
        BitmapCache& cached = state.motionChromeBitmapCache;
        if (cached.bitmap && cached.signature == signature) return S_OK;

        // A single target with the exact parent size/DPI keeps every static
        // element in the same coordinate system as the live HWND target.
        // Four cropped compatible targets looked cheaper on paper, but their
        // independent pixel rounding could stretch the title and toolbar at
        // non-integer monitor scaling.
        const D2D1_PIXEL_FORMAT pixelFormat = state.target->GetPixelFormat();
        ComPtr<ID2D1BitmapRenderTarget> bitmapTarget;
        HRESULT result = state.target->CreateCompatibleRenderTarget(
            nullptr,
            nullptr,
            &pixelFormat,
            D2D1_COMPATIBLE_RENDER_TARGET_OPTIONS_NONE,
            bitmapTarget.ReleaseAndGetAddressOf());
        if (FAILED(result)) return result;
        bitmapTarget->SetTextAntialiasMode(D2D1_TEXT_ANTIALIAS_MODE_CLEARTYPE);
        ComPtr<ID2D1SolidColorBrush> bitmapBrush;
        result = bitmapTarget->CreateSolidColorBrush(
            Color(Ink),
            bitmapBrush.ReleaseAndGetAddressOf());
        if (FAILED(result)) return result;

        state.drawingTargetOverride = bitmapTarget.Get();
        state.drawingBrushOverride = bitmapBrush.Get();
        bitmapTarget->BeginDraw();
        bitmapTarget->SetTransform(D2D1::Matrix3x2F::Identity());
        bitmapTarget->Clear(Color(Canvas));
        DrawTitleBar();
        DrawToolbar();
        DrawTableBase();
        result = bitmapTarget->EndDraw();
        state.drawingTargetOverride = nullptr;
        state.drawingBrushOverride = nullptr;
        if (FAILED(result)) return result;

        ComPtr<ID2D1Bitmap> bitmap;
        result = bitmapTarget->GetBitmap(bitmap.ReleaseAndGetAddressOf());
        if (FAILED(result)) return result;
        cached.bitmap = std::move(bitmap);
        cached.signature = signature;
#if defined(KOTLETKA_ENABLE_TEST_HOOKS)
        ++state.regionBitmapBuildCount;
#endif
        return S_OK;
    }

    void DrawMotionChromeCache()
    {
        if (!state.motionChromeBitmapCache.bitmap) return;
        state.target->DrawBitmap(
            state.motionChromeBitmapCache.bitmap.Get(),
            D2D1::RectF(
                0.0f,
                0.0f,
                state.layout.width,
                state.layout.height),
            1.0f,
            D2D1_BITMAP_INTERPOLATION_MODE_NEAREST_NEIGHBOR);
#if defined(KOTLETKA_ENABLE_TEST_HOOKS)
        ++state.regionBitmapDrawCount;
#endif
    }

    IDWriteTextLayout* BackendNoticeTextLayout(float width);

    D2D1_RECT_F BackendNoticeRectangle()
    {
        const float availableWidth = std::max(240.0f, state.layout.width - 64.0f);
        const float width = std::min(520.0f, availableWidth);
        const float right = std::min(
            state.layout.table.right - 12.0f,
            state.layout.width - 16.0f);
        // A short or empty table must not pull a fatal notice over the toolbar.
        const float bottom = state.layout.height - LogicalPageInset - 12.0f;
        // Three lines fit the usual height; a longer report (several CATs) grows
        // upwards instead of being cut off. The text is 58 DIP narrower.
        float height = 62.0f;
        DWRITE_TEXT_METRICS metrics{};
        IDWriteTextLayout* layout = state.backendError
            ? BackendNoticeTextLayout(std::max(1.0f, width - 58.0f))
            : nullptr;
        if (layout != nullptr && SUCCEEDED(layout->GetMetrics(&metrics)))
        {
            height = std::clamp(
                std::ceil(metrics.height) + 12.0f,
                62.0f,
                std::max(62.0f, state.layout.height * 0.5f));
        }
        return D2D1::RectF(
            right - width,
            bottom - height,
            right,
            bottom);
    }

    D2D1_RECT_F BackendNoticeDismissRectangle()
    {
        const D2D1_RECT_F notice = BackendNoticeRectangle();
        const float center = (notice.top + notice.bottom) * 0.5f;
        return D2D1::RectF(
            notice.right - 38.0f,
            center - 19.0f,
            notice.right - 10.0f,
            center + 19.0f);
    }

    D2D1_RECT_F BackendNoticeTextRectangle()
    {
        const D2D1_RECT_F notice = BackendNoticeRectangle();
        const D2D1_RECT_F dismiss = BackendNoticeDismissRectangle();
        return D2D1::RectF(
            notice.left + 14.0f,
            notice.top + 6.0f,
            dismiss.left - 6.0f,
            notice.bottom - 6.0f);
    }

    // Measured without a height limit; the drawing code sets the real height.
    IDWriteTextLayout* BackendNoticeTextLayout(float width)
    {
        if (state.backendNoticeTextLayout
            && std::abs(state.backendNoticeTextLayoutWidth - width) < 0.01f)
        {
            return state.backendNoticeTextLayout.Get();
        }
        state.backendNoticeTextLayout.Reset();
        state.backendNoticeTextLayoutWidth = width;
        if (!state.writeFactory || !state.fonts.bodyMedium) return nullptr;

        ComPtr<IDWriteTextLayout> layout;
        const HRESULT result = state.writeFactory->CreateTextLayout(
            state.backendMessage.c_str(),
            static_cast<UINT32>(state.backendMessage.size()),
            state.fonts.bodyMedium.Get(),
            width,
            4096.0f,
            layout.ReleaseAndGetAddressOf());
        if (FAILED(result)) return nullptr;
        layout->SetTextAlignment(DWRITE_TEXT_ALIGNMENT_LEADING);
        layout->SetParagraphAlignment(DWRITE_PARAGRAPH_ALIGNMENT_CENTER);
        layout->SetWordWrapping(DWRITE_WORD_WRAPPING_WRAP);
        DWRITE_TRIMMING trimming{
            DWRITE_TRIMMING_GRANULARITY_CHARACTER,
            0,
            0
        };
        ComPtr<IDWriteInlineObject> ellipsis;
        if (SUCCEEDED(state.writeFactory->CreateEllipsisTrimmingSign(
                state.fonts.bodyMedium.Get(),
                ellipsis.ReleaseAndGetAddressOf())))
        {
            layout->SetTrimming(&trimming, ellipsis.Get());
        }
        state.backendNoticeTextLayout = std::move(layout);
        return state.backendNoticeTextLayout.Get();
    }

    void DrawBackendNotice()
    {
        if (!state.backendError || state.backendMessage.empty()) return;
        const D2D1_RECT_F rectangle = BackendNoticeRectangle();
        FillRound(
            D2D1::RectF(
                rectangle.left,
                rectangle.top + 2.0f,
                rectangle.right,
                rectangle.bottom + 2.0f),
            8.0f,
            ShadowInk,
            0.10f);
        FillRound(rectangle, 8.0f, ErrorSoft);
        StrokeRound(rectangle, 8.0f, ErrorBorder, state.layout.hairline);
        const D2D1_RECT_F textRectangle = BackendNoticeTextRectangle();
        if (IDWriteTextLayout* layout = BackendNoticeTextLayout(
                std::max(1.0f, Width(textRectangle))))
        {
            layout->SetMaxHeight(std::max(1.0f, Height(textRectangle)));
            DrawingTarget()->PushAxisAlignedClip(
                textRectangle,
                D2D1_ANTIALIAS_MODE_PER_PRIMITIVE);
            DrawingTarget()->DrawTextLayout(
                D2D1::Point2F(textRectangle.left, textRectangle.top),
                layout,
                Brush(ErrorText),
                D2D1_DRAW_TEXT_OPTIONS_CLIP);
            layout->SetMaxHeight(4096.0f);
            DrawingTarget()->PopAxisAlignedClip();
        }

        const D2D1_RECT_F dismiss = BackendNoticeDismissRectangle();
        const bool dismissHovered = Matches(
            state.hoveredControl,
            Control::BackendNoticeDismiss);
        const bool dismissPressed = Matches(
            state.pressedControl,
            Control::BackendNoticeDismiss);
        if ((dismissPressed && state.pressedInside)
            || (dismissHovered && state.pressedControl.control == Control::None))
        {
            FillRound(
                dismiss,
                6.0f,
                ErrorBorder,
                dismissPressed ? 0.82f : 0.58f);
        }
        const D2D1_POINT_2F center = D2D1::Point2F(
            (dismiss.left + dismiss.right) * 0.5f,
            (dismiss.top + dismiss.bottom) * 0.5f);
        DrawingTarget()->DrawLine(
            D2D1::Point2F(center.x - 4.0f, center.y - 4.0f),
            D2D1::Point2F(center.x + 4.0f, center.y + 4.0f),
            Brush(ErrorText, 0.82f),
            1.25f);
        DrawingTarget()->DrawLine(
            D2D1::Point2F(center.x + 4.0f, center.y - 4.0f),
            D2D1::Point2F(center.x - 4.0f, center.y + 4.0f),
            Brush(ErrorText, 0.82f),
            1.25f);
    }

    HRESULT Render()
    {
        const bool profileFrame = state.profileAnimationFrameRender
            && state.dragPerformanceActive;
        const LONGLONG renderStarted = profileFrame
            ? PerformanceCounterValue()
            : 0;
        HRESULT hr = EnsureDeviceResources();
        if (FAILED(hr)) return hr;
        CalculateLayout();
        ++state.buttonBusyAnimationFrame;
        const bool rowMotion = RowVisualMotionActive();
        const bool motionInterpolating = MotionInterpolationsActive();
        const bool motionVisual =
            motionInterpolating || MotionHighlightsVisible();
        const bool busyVisual = SpinnerRequired();
        // Transparent row bitmaps are safe for drag translation, but the
        // alpha/DirectWrite path is not reliable on every HWND render target:
        // activating an IMU highlight could make all cached row contents
        // transparent. Motion therefore keeps the proven immediate row path;
        // only the opaque static chrome remains cached during its animation.
        bool useCachedRows = rowMotion;
        if (busyVisual) useCachedRows = false;
        if (useCachedRows && FAILED(PrepareRowBitmapCache()))
        {
            // The cache is an optimization only. Any device-specific failure
            // must fall back to the proven immediate row path.
            state.rowBitmapCache.clear();
            useCachedRows = false;
        }
        bool useCachedChrome = (rowMotion || motionVisual)
            && !ThemeAnimationActive()
            && !busyVisual;
        if (useCachedChrome && FAILED(PrepareMotionChromeCache()))
        {
            // The offscreen chrome layer is optional. Never trade a paint
            // failure for performance; the original immediate path remains
            // the authoritative fallback.
            useCachedChrome = false;
        }
        state.target->BeginDraw();
        state.target->SetTransform(D2D1::Matrix3x2F::Identity());
        state.target->Clear(Color(Canvas));
        if (useCachedChrome)
        {
            DrawMotionChromeCache();
        }
        else
        {
            DrawTitleBar();
            DrawToolbar();
            DrawTableBase();
        }
        DrawTable(useCachedRows, false);
        DrawBackendNotice();
        DrawRadioDialog();
        DrawDesignWindowFrame();
        PruneButtonBusyAnimations();
        ++state.fullFrameDrawCount;
        const LONGLONG endDrawStarted = profileFrame
            ? PerformanceCounterValue()
            : 0;
        hr = state.target->EndDraw();
        const LONGLONG presentStarted = profileFrame
            ? PerformanceCounterValue()
            : 0;
        if (profileFrame)
        {
            state.dragRenderCpuMilliseconds.Add(
                PerformanceTicksToMilliseconds(endDrawStarted - renderStarted));
            state.dragEndDrawMilliseconds.Add(
                PerformanceTicksToMilliseconds(presentStarted - endDrawStarted));
            state.dragPresentMilliseconds.Add(0.0);
        }
        if (SUCCEEDED(hr)) RecordDragPerformanceFrame();
        if (hr == D2DERR_RECREATE_TARGET
            || hr == DXGI_ERROR_DEVICE_REMOVED
            || hr == DXGI_ERROR_DEVICE_RESET)
        {
            DiscardDeviceResources();
            return hr;
        }
        return hr;
    }

    void ResizeRenderTarget()
    {
        if (!state.target) return;
        RECT client{};
        GetClientRect(state.window, &client);
        const D2D1_SIZE_U size = D2D1::SizeU(
            static_cast<UINT32>(std::max<LONG>(1, client.right - client.left)),
            static_cast<UINT32>(std::max<LONG>(1, client.bottom - client.top)));
        const HRESULT resizeResult = state.hwndTarget
            ? state.hwndTarget->Resize(size)
            : E_UNEXPECTED;
        if (FAILED(resizeResult))
        {
            Audit(
                L"render.resize_failed",
                { { L"hresult", std::to_wstring(static_cast<long long>(resizeResult)) } });
            DiscardDeviceResources();
            InvalidateRect(state.window, nullptr, FALSE);
            return;
        }
        // The corner path is a fixed local 10x10 geometry.  Recreating it on
        // every WM_SIZE was pure resize-path work and made top-edge live
        // resizing visibly less responsive.
        state.target->SetDpi(static_cast<float>(state.dpi), static_cast<float>(state.dpi));
    }

    D2D1_POINT_2F MousePoint(LPARAM lParam)
    {
        return D2D1::Point2F(ToDip(GET_X_LPARAM(lParam)), ToDip(GET_Y_LPARAM(lParam)));
    }

    int RowAtPoint(D2D1_POINT_2F point)
    {
        const D2D1_RECT_F viewport = TableBodyViewport();
        if (!Contains(viewport, point) || state.layout.rowHeight <= 0.0f) return -1;
        const int index = static_cast<int>(std::floor(
            (state.tableScrollOffset + point.y - viewport.top)
            / state.layout.rowHeight));
        return index >= 0 && index < static_cast<int>(state.presentation.dongles.size()) ? index : -1;
    }

    float RowTop(int row)
    {
        return TableBodyViewport().top
            + static_cast<float>(row) * state.layout.rowHeight
            - state.tableScrollOffset;
    }

    int ReorderTargetRow(D2D1_POINT_2F point)
    {
        const int count = static_cast<int>(state.presentation.dongles.size());
        if (state.selectedRow < 0 || state.selectedRow >= count) return -1;
        const D2D1_RECT_F viewport = TableBodyViewport();
        const float pointerY = std::clamp(
            point.y,
            viewport.top + 1.0f,
            viewport.bottom - 2.0f);
        for (int index = 0; index < count; ++index)
        {
            if (index == state.selectedRow) continue;
            const float center = RowTop(index) + state.layout.rowHeight * 0.5f;
            if (pointerY < center)
            {
                return index - (index > state.selectedRow ? 1 : 0);
            }
        }
        return count - 1;
    }

    D2D1_RECT_F RowActionRectangle(int row)
    {
        const float top = RowTop(row);
        const float bottom = top + state.layout.rowHeight;
        const D2D1_RECT_F cell = CellRect(7, top, bottom);
        return D2D1::RectF(
            (cell.left + cell.right - 88.0f) * 0.5f,
            (top + bottom - 30.0f) * 0.5f,
            (cell.left + cell.right + 88.0f) * 0.5f,
            (top + bottom + 30.0f) * 0.5f);
    }

#if defined(KOTLETKA_ENABLE_TEST_HOOKS)
    LRESULT PackTestPoint(D2D1_POINT_2F point)
    {
        const unsigned int x = static_cast<unsigned int>(std::lround(point.x)) & 0xffffu;
        const unsigned int y = static_cast<unsigned int>(std::lround(point.y)) & 0xffffu;
        return static_cast<LRESULT>((y << 16u) | x);
    }

    LRESULT PackTestRectangleCenter(const D2D1_RECT_F& rectangle)
    {
        return PackTestPoint(D2D1::Point2F(
            (rectangle.left + rectangle.right) * 0.5f,
            (rectangle.top + rectangle.bottom) * 0.5f));
    }
#endif

    bool SameHit(const HitResult& left, const HitResult& right)
    {
        return left.control == right.control && left.row == right.row && left.item == right.item;
    }

    HitResult HitTestUi(D2D1_POINT_2F point)
    {
        if (state.radioDialog.open) return HitTestRadioDialog(point);
        if (state.backendError)
        {
            if (Contains(BackendNoticeDismissRectangle(), point))
            {
                return { Control::BackendNoticeDismiss };
            }
            if (Contains(BackendNoticeRectangle(), point))
            {
                // The notice is painted above the rest of the UI, so its
                // body must also consume pointer input instead of allowing a
                // hidden row or button to activate through it.
                return { Control::BackendNotice };
            }
        }

        if (Contains(state.layout.optimize, point)) return { Control::Optimize };
        if (Contains(state.layout.reset, point)) return { Control::Reset };
        if (Contains(state.layout.bindAll, point)) return { Control::BindAll };
        if (Contains(state.layout.unbindAll, point)) return { Control::UnbindAll };

        const ScrollbarGeometry scrollbar = TableScrollbarGeometry();
        if (scrollbar.visible && Contains(scrollbar.hitTrack, point))
        {
            return {
                Contains(scrollbar.hitThumb, point)
                    ? Control::ScrollbarThumb
                    : Control::ScrollbarTrack
            };
        }

        const int row = RowAtPoint(point);
        if (row >= 0)
        {
            if (Contains(RowActionRectangle(row), point))
            {
                return { Control::RowAction, row };
            }
            return { Control::Row, row };
        }
        return {};
    }

    void SelectRow(int row)
    {
        if (row < 0 || row >= static_cast<int>(state.presentation.dongles.size())) return;
        state.selectedRow = row;
    }

    std::wstring PreviewTrackerId(const Dongle& dongle, int salt)
    {
        std::wstring compact;
        for (wchar_t character : dongle.id)
        {
            if (std::iswalnum(character)) compact.push_back(character);
            if (compact.size() == 8) break;
        }
        while (compact.size() < 8)
        {
            compact.push_back(static_cast<wchar_t>(L'0' + (salt % 10)));
        }
        return L"LHR-" + compact;
    }

    void TogglePairing(int row)
    {
        if (row < 0 || row >= static_cast<int>(state.presentation.dongles.size())) return;
        Dongle& dongle = state.presentation.dongles[static_cast<std::size_t>(row)];
        if (!dongle.trackerConnected)
        {
            dongle.tracker = PreviewTrackerId(dongle, row);
            dongle.trackerConnected = true;
            dongle.inactive = false;
        }
        else
        {
            dongle.tracker.clear();
            dongle.trackerConnected = false;
            dongle.inactive = true;
        }
    }

    std::wstring DongleKey(const Dongle& dongle)
    {
        return dongle.uid.empty() ? dongle.id : dongle.uid;
    }

    void RebuildDongleIndex()
    {
        state.dongleIndexByUid.clear();
        state.dongleIndexByUid.reserve(state.presentation.dongles.size());
        for (std::size_t index = 0; index < state.presentation.dongles.size(); ++index)
        {
            const Dongle& dongle = state.presentation.dongles[index];
            if (!dongle.uid.empty())
            {
                state.dongleIndexByUid[dongle.uid] = index;
            }
        }
    }

    std::wstring HitDeviceKey(const HitResult& hit)
    {
        if (hit.row < 0 || hit.row >= static_cast<int>(state.presentation.dongles.size()))
        {
            return L"";
        }
        return DongleKey(state.presentation.dongles[static_cast<std::size_t>(hit.row)]);
    }

    void AuditUiEvent(
        const std::wstring& event,
        const HitResult& hit,
        D2D1_POINT_2F point,
        const std::wstring& detail = L"")
    {
        if (!state.diagnosticsEnabled) return;
        const std::wstring control = ControlName(hit.control);
        const std::wstring uid = HitDeviceKey(hit);
        const std::wstring row = std::to_wstring(hit.row);
        const std::wstring item = std::to_wstring(hit.item);
        const std::wstring x = std::to_wstring(static_cast<int>(std::lround(point.x)));
        const std::wstring y = std::to_wstring(static_cast<int>(std::lround(point.y)));
        Audit(
            L"ui." + event,
            {
                { L"control", control },
                { L"uid", uid },
                { L"row", row },
                { L"item", item },
                { L"x", x },
                { L"y", y },
                { L"detail", detail },
            });
    }

    std::vector<std::wstring> VisibleRowOrder()
    {
        std::vector<std::wstring> result;
        result.reserve(state.presentation.dongles.size());
        for (const Dongle& dongle : state.presentation.dongles)
        {
            result.push_back(DongleKey(dongle));
        }
        return result;
    }

    std::wstring JoinArguments(const std::vector<std::wstring>& arguments)
    {
        std::wostringstream result;
        for (std::size_t index = 0; index < arguments.size(); ++index)
        {
            if (index != 0) result << L" | ";
            result << arguments[index];
        }
        return result.str();
    }

    bool SendBackend(
        const std::wstring& command,
        const std::vector<std::wstring>& arguments = {})
    {
        if (PreviewMode()) return false;
        const bool deviceOperation = command == L"PAIR"
            || command == L"UNPAIR";
        const std::wstring deviceKey = deviceOperation && !arguments.empty()
            ? arguments.front()
            : L"";
        if (deviceOperation && deviceKey.empty())
        {
            SuppressBackendError(
                command,
                L"",
                L"",
                L"EMPTY_DEVICE_UID",
                L"Internal error: the UID of the selected dongle is unknown",
                L"internal_rejected_command");
            Audit(
                L"backend.command.rejected_empty_device",
                { { L"command", command } });
            return false;
        }
        if (!state.backend.Running() || !state.backendReady)
        {
            SuppressBackendError(
                command,
                L"",
                deviceKey,
                L"BACKEND_NOT_READY",
                state.backend.Running()
                    ? L"The coordinator backend has not passed the compatibility check yet"
                    : L"The coordinator backend is not running",
                L"control_should_be_blocked");
            Audit(
                L"backend.command.rejected_not_ready",
                { { L"command", command } });
            return false;
        }
        if (state.backendError
            && state.backendErrorOperation == command
            && state.backendErrorDeviceKey == deviceKey)
        {
            // A deliberate retry is a new UI transaction. Remove the stale
            // failure immediately; a fresh failure will create a new notice.
            ClearBackendError(L"retry_started");
        }
        const std::wstring requestId = std::to_wstring(state.nextRequestId++);
        const std::uint64_t queuedAt = GetTickCount64();
        const bool eligibleImmediately = state.pending.actions.empty();
        PendingAction pending;
        pending.requestId = requestId;
        pending.operation = command;
        pending.deviceKey = deviceKey;
        pending.queuedAtMilliseconds = queuedAt;
        pending.eligibleAtMilliseconds = eligibleImmediately ? queuedAt : 0;
        CapturePendingPresentation(pending);
        state.pending.actions.push_back(std::move(pending));
        UpdateSpinnerTimer();
        InvalidateRect(state.window, nullptr, FALSE);
        Audit(
            L"backend.command.requested",
            {
                { L"command", command },
                { L"request_id", requestId },
                { L"device_uid", deviceKey },
                { L"argument_count", std::to_wstring(arguments.size()) },
                { L"arguments", JoinArguments(arguments) },
            });
        if (!state.backend.Send(command, arguments, requestId))
        {
            RemovePending(requestId, command);
            SetBackendReady(false);
            state.backend.Stop();
            const bool restarted = !state.backendWorkspace.empty()
                && state.backend.Start(
                    state.window,
                    state.backendWorkspace,
                    AllowDevelopmentBackend(),
                    state.diagnosticsEnabled);
            if (restarted)
            {
                SuppressBackendError(
                    command,
                    requestId,
                    deviceKey,
                    L"COMMAND_TRANSPORT_RECOVERED",
                    L"The command was not sent; the backend was restarted automatically",
                    L"backend_restarted");
            }
            else
            {
                SetBackendError(
                    L"BACKEND",
                    requestId,
                    deviceKey,
                    L"The backend command channel is unavailable and could not be restored");
            }
            Audit(
                L"backend.command.send_failed",
                {
                    { L"command", command },
                    { L"request_id", requestId },
                    { L"device_uid", deviceKey },
                    { L"backend_restarted", restarted ? L"1" : L"0" },
            });
            return false;
        }
        if (command == L"PREVIEW_OPTIMIZATION")
        {
            state.pending.optimizationWorkflowActive = true;
        }
        if (command == L"PREVIEW_HOP_PLAN")
        {
            state.pending.hopPlanWorkflowActive = true;
        }

        Audit(
            L"backend.command.sent",
            {
                { L"command", command },
                { L"request_id", requestId },
                { L"device_uid", deviceKey },
            });
        return true;
    }

    void ApplyPreviewHopPlan()
    {
        for (Dongle& dongle : state.presentation.dongles)
        {
            if (dongle.role != Role::Cat
                || dongle.hopState != L"STALE"
                || dongle.hopRecommended < 0)
            {
                continue;
            }
            dongle.hopAnchor = dongle.hopRecommended;
            dongle.hopPlanAnchor = dongle.hopRecommended;
            dongle.hopCorrections = 1;
            dongle.hopState = L"APPLIED";
        }
    }

    void Activate(const HitResult& hit)
    {
        if (ActionBlocked(hit))
        {
            AuditUiEvent(L"control.blocked", hit, state.pointer, L"pending");
            return;
        }
        AuditUiEvent(L"control.activate", hit, state.pointer);
        switch (hit.control)
        {
        case Control::Optimize:
        case Control::Reset:
            OpenRadioDialog(hit.control == Control::Reset);
            break;
        case Control::RadioSelectAll:
        case Control::RadioItem:
        case Control::RadioSubmit:
        case Control::RadioCancel:
            ActivateRadioDialog(hit);
            break;
        case Control::BindAll:
            if (PairAllBusy()) break;
            if (!PreviewMode())
            {
                if (SendBackend(L"PAIR_ALL"))
                {
                    state.pending.pairAllActive = true;
                    UpdateSpinnerTimer();
                    InvalidateRect(state.window, nullptr, FALSE);
                }
                break;
            }
            for (int row = 0; row < static_cast<int>(state.presentation.dongles.size()); ++row)
            {
                Dongle& dongle = state.presentation.dongles[static_cast<std::size_t>(row)];
                if (!dongle.trackerConnected)
                {
                    dongle.tracker = PreviewTrackerId(dongle, row);
                    dongle.trackerConnected = true;
                    dongle.inactive = false;
                }
            }
            break;
        case Control::UnbindAll:
            if (UnpairAllPending()) break;
            if (!PreviewMode())
            {
                SendBackend(L"UNPAIR_ALL");
                break;
            }
            for (Dongle& dongle : state.presentation.dongles)
            {
                {
                    dongle.tracker.clear();
                    dongle.trackerConnected = false;
                    dongle.inactive = true;
                }
            }
            break;
        case Control::RowAction:
            if (!PreviewMode()
                && hit.row >= 0
                && hit.row < static_cast<int>(state.presentation.dongles.size()))
            {
                const Dongle& dongle = state.presentation.dongles[static_cast<std::size_t>(hit.row)];
                const std::wstring deviceKey = DongleKey(dongle);
                if (RowActionBusy(dongle)) break;
                SendBackend(
                    RowActionCommand(dongle),
                    { deviceKey });
            }
            else
            {
                TogglePairing(hit.row);
            }
            break;
        case Control::BackendNoticeDismiss:
            ClearBackendError(L"user");
            break;
        default:
            break;
        }
    }

    bool DragAutoScrollActive()
    {
        if (!state.dragging
            || state.syntheticDragTransaction
            || !PointerCaptureOwned(state.window))
        {
            return false;
        }
        const D2D1_RECT_F viewport = TableBodyViewport();
        return (state.pointer.y < viewport.top + DragAutoScrollEdge
                    && state.tableScrollOffset > 0.0f)
            || (state.pointer.y > viewport.bottom - DragAutoScrollEdge
                && state.tableScrollOffset < MaximumTableScrollOffset());
    }

    bool AnimationFramesActive()
    {
        // A captured drag must remain display-clock driven even when Windows
        // coalesces WM_MOUSEMOVE for hundreds of milliseconds under external
        // UI load. The cursor is sampled again immediately before each frame.
        return state.dragging
            || !state.rowAnimations.empty()
            || DragAutoScrollActive()
            || ThemeAnimationActive()
            || MotionInterpolationsActive()
            || state.radioDialog.busy;
    }

    void UpdateAnimationUiPriority()
    {
        if (state.dragging || AnimationFramesActive())
        {
            RaiseAnimationUiPriority();
        }
        else
        {
            RestoreAnimationUiPriority();
        }
    }

    void AdvanceAnimationFrame()
    {
        const double now = AnimationTimeSeconds();
        const double rowAnimationNow = AdvanceRowAnimationClock(now);
        AdvanceThemeAnimation(now);
        AdvanceMotionInterpolations(now);
        state.rowAnimations.erase(
            std::remove_if(
                state.rowAnimations.begin(),
                state.rowAnimations.end(),
                [&](const RowAnimation& animation)
                {
                    return rowAnimationNow - animation.startedAt
                        >= RowAnimationDurationSeconds;
                }),
            state.rowAnimations.end());
        AdvanceDragAutoScrollFrame();

    }

    DWORD WINAPI AnimationFrameThreadMain(void* context)
    {
        SetThreadDescription(GetCurrentThread(), L"Kotletka animation clock");
        SetThreadPriority(GetCurrentThread(), THREAD_PRIORITY_HIGHEST);
        THREAD_POWER_THROTTLING_STATE power{};
        power.Version = THREAD_POWER_THROTTLING_CURRENT_VERSION;
        power.ControlMask = THREAD_POWER_THROTTLING_EXECUTION_SPEED;
        power.StateMask = 0;
        SetThreadInformation(
            GetCurrentThread(),
            ThreadPowerThrottling,
            &power,
            sizeof(power));

        DWORD mmcssTaskIndex = 0;
        SetLastError(ERROR_SUCCESS);
        HANDLE mmcssHandle = AvSetMmThreadCharacteristicsW(
            L"Games",
            &mmcssTaskIndex);
        if (mmcssHandle == nullptr)
        {
            InterlockedExchange(
                &state.animationClockMmcssLastError,
                static_cast<LONG>(GetLastError()));
        }
        else
        {
            InterlockedExchange(&state.animationClockMmcssActive, 1);
            if (AvSetMmThreadPriority(mmcssHandle, AVRT_PRIORITY_HIGH))
            {
                InterlockedExchange(&state.animationClockMmcssPriorityRaised, 1);
                InterlockedExchange(
                    &state.animationClockMmcssLastError,
                    ERROR_SUCCESS);
            }
            else
            {
                InterlockedExchange(
                    &state.animationClockMmcssLastError,
                    static_cast<LONG>(GetLastError()));
            }
        }

        // A dedicated, performance-QoS clock replaces the generic process
        // thread pool.  Chromium similarly keeps compositor work away from
        // ordinary application tasks.  The thread itself performs no drawing:
        // it only waits for DWM's display cadence and wakes the UI thread.
        while (WaitForSingleObject(state.animationFrameEvent, INFINITE)
            == WAIT_OBJECT_0)
        {
            if (InterlockedCompareExchange(
                    &state.animationFrameStopping,
                    0,
                    0) != 0)
            {
                break;
            }
            const LONGLONG clockStarted = PerformanceCounterValue();
            const LONGLONG requested = InterlockedExchange64(
                &state.animationFrameRequestedCounter,
                0);
            InterlockedExchange64(
                &state.animationFrameClockScheduleTicks,
                requested > 0 && clockStarted >= requested
                    ? clockStarted - requested
                    : 0);
            const LONGLONG clockWaitStarted = PerformanceCounterValue();
            if (FAILED(DwmFlush()))
            {
                Sleep(AnimationFallbackIntervalMilliseconds);
            }
            const LONGLONG clockWaitFinished = PerformanceCounterValue();
            InterlockedExchange64(
                &state.animationFrameClockWaitTicks,
                clockWaitFinished - clockWaitStarted);
            InterlockedExchange64(
                &state.animationFramePostedCounter,
                clockWaitFinished);
            const HWND window = static_cast<HWND>(context);
            if (InterlockedCompareExchange(
                    &state.animationFrameStopping,
                    0,
                    0) == 0
                && IsWindow(window)
                && PostMessageW(window, AnimationFrameMessage, 0, 0))
            {
                continue;
            }
            InterlockedExchange64(&state.animationFramePostedCounter, 0);
            InterlockedExchange64(&state.animationFrameClockScheduleTicks, 0);
            InterlockedExchange64(&state.animationFrameClockWaitTicks, 0);
            InterlockedExchange(&state.animationFramePending, 0);
        }
        if (mmcssHandle != nullptr)
        {
            AvRevertMmThreadCharacteristics(mmcssHandle);
        }
        InterlockedExchange(&state.animationClockMmcssActive, 0);
        InterlockedExchange(&state.animationClockMmcssPriorityRaised, 0);
        InterlockedExchange64(&state.animationFrameRequestedCounter, 0);
        InterlockedExchange64(&state.animationFrameClockScheduleTicks, 0);
        InterlockedExchange(&state.animationFramePending, 0);
        return 0;
    }

    void CaptureAnimationFrameDispatchProfile()
    {
        const LONGLONG received = PerformanceCounterValue();
        const LONGLONG posted = InterlockedExchange64(
            &state.animationFramePostedCounter,
            0);
        const LONGLONG clockSchedule = InterlockedExchange64(
            &state.animationFrameClockScheduleTicks,
            0);
        const LONGLONG clockWait = InterlockedExchange64(
            &state.animationFrameClockWaitTicks,
            0);
        if (!state.dragPerformanceActive) return;

        if (clockSchedule > 0)
        {
            state.dragClockScheduleMilliseconds.Add(
                PerformanceTicksToMilliseconds(clockSchedule));
        }
        if (clockWait > 0)
        {
            state.dragClockWaitMilliseconds.Add(
                PerformanceTicksToMilliseconds(clockWait));
        }
        if (posted > 0 && received >= posted)
        {
            state.dragDispatchMilliseconds.Add(
                PerformanceTicksToMilliseconds(received - posted));
        }
        if (state.dragLastPointerMessageAt > 0.0)
        {
            state.dragPointerAgeMilliseconds.Add(std::max(
                0.0,
                AnimationTimeSeconds() - state.dragLastPointerMessageAt) * 1000.0);
        }

        POINT cursor{};
        if (GetCursorPos(&cursor) && ScreenToClient(state.window, &cursor))
        {
            const float scale = 96.0f / static_cast<float>(std::max<UINT>(96, state.dpi));
            const float cursorX = static_cast<float>(cursor.x) * scale;
            const float cursorY = static_cast<float>(cursor.y) * scale;
            state.dragCursorDeltaDip.Add(std::hypot(
                static_cast<double>(cursorX - state.pointer.x),
                static_cast<double>(cursorY - state.pointer.y)));
        }
    }

    void ScheduleRowAnimationFrame()
    {
        if (!AnimationFramesActive()) return;
        RaiseAnimationUiPriority();
        if (state.animationFrameThread != nullptr
            && state.animationFrameEvent != nullptr)
        {
            if (InterlockedCompareExchange(
                    &state.animationFramePending,
                    1,
                    0) == 0)
            {
                InterlockedExchange64(
                    &state.animationFrameRequestedCounter,
                    PerformanceCounterValue());
                if (!SetEvent(state.animationFrameEvent))
                {
                    InterlockedExchange64(
                        &state.animationFrameRequestedCounter,
                        0);
                    InterlockedExchange(&state.animationFramePending, 0);
                }
            }
            return;
        }
        if (!state.animationFallbackTimerRunning
            && SetTimer(
                state.window,
                AnimationTimerId,
                AnimationFallbackIntervalMilliseconds,
                nullptr) != 0)
        {
            state.animationFallbackTimerRunning = true;
        }
    }

    void UpdateStableRowOrderFromPresentation();
    std::vector<std::wstring> CurrentRowOrder();

    bool MoveSelectedRow(int targetRow)
    {
        if (state.selectedRow < 0
            || state.selectedRow >= static_cast<int>(state.presentation.dongles.size()))
        {
            return false;
        }
        targetRow = std::clamp(targetRow, 0, static_cast<int>(state.presentation.dongles.size()) - 1);
        if (targetRow == state.selectedRow) return false;

        const double now = AdvanceRowAnimationClock(AnimationTimeSeconds());
        std::unordered_map<std::wstring, float> oldVisualPositions;
        oldVisualPositions.reserve(state.presentation.dongles.size());
        for (int index = 0; index < static_cast<int>(state.presentation.dongles.size()); ++index)
        {
            const Dongle& dongle = state.presentation.dongles[static_cast<std::size_t>(index)];
            const float offset = RowAnimationOffset(dongle, now);
            oldVisualPositions.emplace(
                VisualDongleKey(dongle),
                static_cast<float>(index) * state.layout.rowHeight + offset);
        }

        Dongle moved = std::move(state.presentation.dongles[static_cast<std::size_t>(state.selectedRow)]);
        state.presentation.dongles.erase(state.presentation.dongles.begin() + state.selectedRow);
        state.presentation.dongles.insert(state.presentation.dongles.begin() + targetRow, std::move(moved));
        state.selectedRow = targetRow;
        RebuildDongleIndex();
        UpdateStableRowOrderFromPresentation();
        state.rowOrderDirty = true;

        state.rowAnimations.clear();
        for (int index = 0; index < static_cast<int>(state.presentation.dongles.size()); ++index)
        {
            const std::wstring& key = VisualDongleKey(
                state.presentation.dongles[static_cast<std::size_t>(index)]);
            const auto previous = oldVisualPositions.find(key);
            if (previous == oldVisualPositions.end()) continue;
            const float newPosition = static_cast<float>(index)
                * state.layout.rowHeight;
            const float offset = previous->second - newPosition;
            if (std::abs(offset) > 0.1f)
            {
                state.rowAnimations.push_back({ key, offset, now });
            }
        }
        if (!state.rowAnimations.empty())
        {
            ScheduleRowAnimationFrame();
        }
        return true;
    }

    void RefreshCapturedDragPointer()
    {
        if (!state.dragging
            || state.syntheticDragTransaction
            || !PointerCaptureOwned(state.window)
            || (GetAsyncKeyState(VK_LBUTTON) & 0x8000) == 0)
        {
            return;
        }

        POINT cursor{};
        if (!GetCursorPos(&cursor) || !ScreenToClient(state.window, &cursor))
        {
            return;
        }
        const D2D1_POINT_2F point = D2D1::Point2F(
            ToDip(cursor.x),
            ToDip(cursor.y));
        state.pointer = point;
        const int targetRow = ReorderTargetRow(point);
        if (targetRow >= 0)
        {
            MoveSelectedRow(targetRow);
        }
        state.hoveredRow = -1;
        state.hoveredControl = {};
    }

    void AdvanceDragAutoScrollFrame()
    {
        if (!DragAutoScrollActive()) return;
        const D2D1_RECT_F viewport = TableBodyViewport();
        int direction = 0;
        float proximity = 0.0f;
        if (state.pointer.y < viewport.top + DragAutoScrollEdge)
        {
            direction = -1;
            proximity = (viewport.top + DragAutoScrollEdge - state.pointer.y)
                / DragAutoScrollEdge;
        }
        else if (state.pointer.y > viewport.bottom - DragAutoScrollEdge)
        {
            direction = 1;
            proximity = (state.pointer.y - (viewport.bottom - DragAutoScrollEdge))
                / DragAutoScrollEdge;
        }
        if (direction == 0) return;
        proximity = std::clamp(proximity, 0.0f, 1.0f);
        // Exact Web reference: 1..5 DIP per display frame with a quadratic
        // proximity curve.  The old fixed 10-DIP step was twice the Web
        // maximum and made both edges feel uncontrollably fast.
        const float speed = 1.0f + 4.0f * proximity * proximity;
        const float before = state.tableScrollOffset;
        state.tableScrollOffset += static_cast<float>(direction) * speed;
        ClampTableScrollOffset();
        if (std::abs(state.tableScrollOffset - before) < 0.5f) return;
        const int targetRow = ReorderTargetRow(state.pointer);
        if (targetRow >= 0) MoveSelectedRow(targetRow);
    }

    void FinishRowDrag(bool wasDragging, int originRow)
    {
        if (!wasDragging || !state.rowOrderDirty) return;
        const std::wstring uid = (
            state.selectedRow >= 0
            && state.selectedRow < static_cast<int>(state.presentation.dongles.size()))
            ? DongleKey(state.presentation.dongles[static_cast<std::size_t>(state.selectedRow)])
            : L"";
        Audit(
            L"ui.row.reordered",
            {
                { L"uid", uid },
                { L"from", std::to_wstring(originRow) },
                { L"to", std::to_wstring(state.selectedRow) },
                { L"row_count", std::to_wstring(state.presentation.dongles.size()) },
            });
        if (!PreviewMode())
        {
            SendBackend(L"SET_ROW_ORDER", CurrentRowOrder());
        }
    }

    void ClampScroll()
    {
        ClampTableScrollOffset();
    }

    void EnsureRowVisible(int row)
    {
        if (row < 0 || row >= static_cast<int>(state.presentation.dongles.size())) return;
        const float viewportHeight = Height(TableBodyViewport());
        const float rowTop = static_cast<float>(row) * state.layout.rowHeight;
        const float rowBottom = rowTop + state.layout.rowHeight;
        if (rowTop < state.tableScrollOffset)
        {
            state.tableScrollOffset = rowTop;
        }
        else if (rowBottom > state.tableScrollOffset + viewportHeight)
        {
            state.tableScrollOffset = rowBottom - viewportHeight;
        }
        ClampTableScrollOffset();
    }

    void ScrollTableFromThumb(float pointerY, float dragOffset)
    {
        const ScrollbarGeometry geometry = TableScrollbarGeometry();
        if (!geometry.visible || geometry.thumbTravel <= 0.0f) return;
        const float thumbTop = std::clamp(
            pointerY - geometry.track.top - dragOffset,
            0.0f,
            geometry.thumbTravel);
        state.tableScrollOffset = thumbTop
            * geometry.scrollTravel / geometry.thumbTravel;
        ClampTableScrollOffset();
    }

    Role ParseBackendRole(const std::wstring& role)
    {
        if (role == L"CAT") return Role::Cat;
        return Role::Stock;
    }

    std::wstring ChannelLabel(int frequency)
    {
        wchar_t value[8]{};
        swprintf_s(value, L"%02d", frequency);
        return value;
    }

    Dongle ConvertBackendDongle(const kotletka::BackendDongle& source)
    {
        Dongle result;
        result.id = source.serial;
        result.role = ParseBackendRole(source.role);
        for (std::size_t index = 0; index < result.channels.size(); ++index)
        {
            result.channels[index] = {
                ChannelLabel(source.channels[index].frequency),
                source.channels[index].rssi,
                source.channels[index].hasRssi
            };
        }
        result.sync = source.hasSyncConfigured && source.syncConfigured
            ? (source.hasSyncPhase
                ? std::to_wstring(source.syncPhaseUs)
                : L"SYNC")
            : L"—";
        result.usb = source.usbDomain;
        result.trackerConnected = source.trackerLink == L"CONNECTED";
        result.trackerIdentityFailed =
            source.trackerIdentity == L"FAILED";
        if (source.trackerIdentity == L"KNOWN")
        {
            result.tracker = source.trackerSerial;
        }
        else if (source.trackerIdentity == L"PENDING")
        {
            result.tracker = L"Connecting";
        }
        else if (source.trackerIdentity == L"FAILED")
        {
            result.tracker = L"ID not read";
        }
        result.readOnly = source.readOnly;
        result.inactive = !result.trackerConnected;
        result.uid = source.uid;
        result.error = source.error.empty()
            ? source.trackerIdentityError
            : source.error;
        result.pairing = !source.pairingState.empty();
        result.hopSupport = source.hopSupport;
        result.hopState = source.hopState;
        result.firmwareVersion = source.firmwareVersion;
        result.hopAnchor = source.hasHopAnchor ? source.hopAnchor : -1;
        result.hopPlanAnchor = source.hasHopPlanAnchor
            ? source.hopPlanAnchor
            : -1;
        result.hopCorrections = source.hasHopCorrections
            ? source.hopCorrections
            : -1;
        result.hopRecommended = source.hasHopRecommended
            ? source.hopRecommended
            : -1;
        return result;
    }

    void MergeVisibleRowOrderIntoStableRegistry(
        const std::vector<std::wstring>& visible)
    {
        if (state.stableRowOrder.empty())
        {
            state.stableRowOrder = visible;
            return;
        }

        std::unordered_set<std::wstring> known(
            state.stableRowOrder.begin(),
            state.stableRowOrder.end());
        known.reserve(state.stableRowOrder.size() + visible.size());
        for (const std::wstring& key : visible)
        {
            if (known.insert(key).second)
            {
                state.stableRowOrder.push_back(key);
            }
        }

        // Replace only slots belonging to currently visible rows. Missing
        // rows keep their exact slots. This works both for manual reordering
        // and for a backend order which reveals a receiver that was absent at
        // startup.
        const std::unordered_set<std::wstring> visibleSet(
            visible.begin(),
            visible.end());
        std::vector<std::wstring> merged;
        merged.reserve(state.stableRowOrder.size());
        std::size_t visibleIndex = 0;
        for (const std::wstring& key : state.stableRowOrder)
        {
            if (visibleSet.find(key) != visibleSet.end())
            {
                merged.push_back(visible[visibleIndex++]);
            }
            else
            {
                merged.push_back(key);
            }
        }
        state.stableRowOrder = std::move(merged);
    }

    void ReconcileStableRowOrder(
        const std::vector<Dongle>& incoming,
        bool complete)
    {
        std::vector<std::wstring> incomingOrder;
        incomingOrder.reserve(incoming.size());
        std::unordered_set<std::wstring> incomingSeen;
        incomingSeen.reserve(incoming.size());
        for (const Dongle& dongle : incoming)
        {
            const std::wstring key = DongleKey(dongle);
            if (!key.empty() && incomingSeen.insert(key).second)
            {
                incomingOrder.push_back(key);
            }
        }

        // STARTUP discovery is intentionally fast and may be incomplete. The
        // first complete snapshot establishes the registry. Every later
        // backend snapshot is already sorted by the saved settings, so merge
        // that visible order into the registry without deleting hidden UIDs.
        if (complete && !state.stableRowOrderInitializedFromComplete)
        {
            state.stableRowOrder = std::move(incomingOrder);
            state.stableRowOrderInitializedFromComplete = true;
            return;
        }

        // A periodic snapshot can race the SET_ROW_ORDER acknowledgement and
        // still contain the previous backend order. Keep the local drag order
        // until persistence finishes; a later authoritative snapshot either
        // confirms it or restores the old order after an error.
        if (!IsPending(L"", { L"SET_ROW_ORDER" }))
        {
            MergeVisibleRowOrderIntoStableRegistry(incomingOrder);
            return;
        }

        std::unordered_set<std::wstring> known(
            state.stableRowOrder.begin(),
            state.stableRowOrder.end());
        known.reserve(state.stableRowOrder.size() + incomingOrder.size());
        for (const std::wstring& key : incomingOrder)
        {
            if (known.insert(key).second)
            {
                state.stableRowOrder.push_back(key);
            }
        }
    }

    void UpdateStableRowOrderFromPresentation()
    {
        MergeVisibleRowOrderIntoStableRegistry(VisibleRowOrder());
    }

    std::vector<std::wstring> CurrentRowOrder()
    {
        return state.stableRowOrder.empty()
            ? VisibleRowOrder()
            : state.stableRowOrder;
    }

    void CarrySnapshotAnimationState(
        const Dongle& current,
        Dongle& next,
        double now)
    {
        const bool trackerTransitionActive =
            current.trackerTransitionAnimating
            && now - current.trackerTransitionStartedAt
                < TrackerValueAnimationDurationSeconds;
        const bool retargetAvailabilityTransition = trackerTransitionActive
            && next.tracker != current.tracker
            && next.tracker.empty() == current.tracker.empty()
            && current.previousTracker.empty() != current.tracker.empty();
        const bool preserveTrackerTransition = trackerTransitionActive
            && (next.tracker == current.tracker
                || retargetAvailabilityTransition);
        if (preserveTrackerTransition)
        {
            next.previousTracker = current.previousTracker;
            next.trackerTransitionStartedAt = current.trackerTransitionStartedAt;
            next.trackerTransitionAnimating = true;
            next.trackerTransitionHoldsActionBusy =
                current.trackerTransitionHoldsActionBusy;
        }
        else if (next.tracker != current.tracker
            && next.tracker != current.previousTracker)
        {
            next.previousTracker = current.tracker;
            next.trackerTransitionStartedAt = now;
            next.trackerTransitionAnimating = true;
            next.trackerTransitionHoldsActionBusy = true;
        }

        const bool syncTransitionActive = current.syncTransitionAnimating
            && now - current.syncTransitionStartedAt
                < SyncValueAnimationDurationSeconds;
        const bool preserveSyncTransition = syncTransitionActive
            && (next.sync == current.sync
                || (next.sync != current.sync
                    && next.sync != current.previousSync));
        if (preserveSyncTransition)
        {
            next.previousSync = current.previousSync;
            next.syncTransitionStartedAt = current.syncTransitionStartedAt;
            next.syncTransitionAnimating = true;
        }
        else if (next.sync != current.sync
            && next.sync != current.previousSync)
        {
            next.previousSync = current.sync;
            next.syncTransitionStartedAt = now;
            next.syncTransitionAnimating = true;
        }

        const StatusVisual currentStatus = CurrentStatusVisual(current);
        const StatusVisual nextStatus = CurrentStatusVisual(next);
        const bool statusTransitionActive = current.statusTransitionAnimating
            && now - current.statusTransitionStartedAt
                < StatusValueAnimationDurationSeconds;
        const bool preserveStatusTransition = statusTransitionActive
            && (SameStatusVisual(nextStatus, currentStatus)
                || (!SameStatusVisual(nextStatus, currentStatus)
                    && !SameStatusVisual(
                        nextStatus,
                        current.previousStatus)));
        if (preserveStatusTransition)
        {
            next.previousStatus = current.previousStatus;
            next.statusTransitionStartedAt = current.statusTransitionStartedAt;
            next.statusTransitionAnimating = true;
        }
        else if (!SameStatusVisual(nextStatus, currentStatus)
            && !SameStatusVisual(nextStatus, current.previousStatus))
        {
            next.previousStatus = currentStatus;
            next.statusTransitionStartedAt = now;
            next.statusTransitionAnimating = true;
        }

        for (std::size_t index = 0; index < next.channels.size(); ++index)
        {
            Channel& nextChannel = next.channels[index];
            const Channel& currentChannel = current.channels[index];
            // Raw RSSI is telemetry, not a semantic UI state. Numeric changes
            // must be displayed immediately; only frequency and RSSI
            // availability participate in the 160-ms appearance transition.
            const bool samePresentation =
                nextChannel.frequency == currentChannel.frequency
                && nextChannel.hasRssi == currentChannel.hasRssi;
            const bool returnsToOrigin =
                nextChannel.frequency == currentChannel.previousFrequency
                && nextChannel.hasRssi == currentChannel.previousHasRssi;
            const bool presentationTransitionActive =
                currentChannel.valueTransitionAnimating
                && now - currentChannel.valueTransitionStartedAt
                    < ChannelValueAnimationDurationSeconds;
            const bool preserveTransition = presentationTransitionActive
                && (samePresentation || !returnsToOrigin);
            if (preserveTransition)
            {
                nextChannel.previousFrequency = currentChannel.previousFrequency;
                nextChannel.previousRssi = currentChannel.previousRssi;
                nextChannel.previousHasRssi = currentChannel.previousHasRssi;
                nextChannel.valueTransitionStartedAt =
                    currentChannel.valueTransitionStartedAt;
                nextChannel.valueTransitionAnimating = true;
            }
            else if (!samePresentation && !returnsToOrigin)
            {
                nextChannel.previousFrequency = currentChannel.frequency;
                nextChannel.previousRssi = currentChannel.rssi;
                nextChannel.previousHasRssi = currentChannel.hasRssi;
                nextChannel.valueTransitionStartedAt = now;
                nextChannel.valueTransitionAnimating = true;
            }
        }

        next.motionInterpolationStartIntensity =
            current.motionInterpolationStartIntensity;
        next.motionTargetIntensity = current.motionTargetIntensity;
        next.motionVisibleIntensity = current.motionVisibleIntensity;
        next.motionInterpolationStartedAt = current.motionInterpolationStartedAt;
    }

#if defined(KOTLETKA_ENABLE_TEST_HOOKS)
    void ApplyTrackerPresentationForTest(
        Dongle& dongle,
        std::wstring nextTracker)
    {
        const double now = AnimationTimeSeconds();
        const StatusVisual previousStatus = CurrentStatusVisual(dongle);

        if (nextTracker != dongle.tracker)
        {
            const bool active = TrackerValueAnimationActive(dongle);
            const bool sameAvailability =
                nextTracker.empty() == dongle.tracker.empty();
            const bool availabilityTransition = active
                && dongle.previousTracker.empty()
                    != dongle.tracker.empty();
            if (active && nextTracker == dongle.previousTracker)
            {
                // The lifecycle returned to the exact visual origin before
                // the crossfade completed. Land on it instead of flashing a
                // second transition in the opposite direction.
                dongle.tracker = std::move(nextTracker);
                dongle.trackerTransitionAnimating = false;
                dongle.trackerTransitionHoldsActionBusy = false;
            }
            else if (availabilityTransition && sameAvailability)
            {
                // PENDING followed by KNOWN retargets the same appearance
                // transition without restarting its clock or returning the
                // placeholder to full opacity.
                dongle.tracker = std::move(nextTracker);
            }
            else
            {
                dongle.previousTracker = dongle.tracker;
                dongle.tracker = std::move(nextTracker);
                dongle.trackerTransitionStartedAt = now;
                dongle.trackerTransitionAnimating = true;
                dongle.trackerTransitionHoldsActionBusy = false;
            }
        }

        dongle.trackerConnected = true;
        dongle.trackerIdentityFailed = false;
        dongle.pairing = false;
        dongle.inactive = false;
        const StatusVisual currentStatus = CurrentStatusVisual(dongle);
        if (!SameStatusVisual(previousStatus, currentStatus))
        {
            if (StatusValueAnimationActive(dongle)
                && SameStatusVisual(currentStatus, dongle.previousStatus))
            {
                dongle.statusTransitionAnimating = false;
            }
            else if (!StatusValueAnimationActive(dongle))
            {
                dongle.previousStatus = previousStatus;
                dongle.statusTransitionStartedAt = now;
                dongle.statusTransitionAnimating = true;
            }
        }
    }
#endif

    struct SyncSnapshotSummary
    {
        std::size_t managedRows{};
        std::size_t enabledRows{};
        std::size_t lockedRows{};
        std::size_t offRows{};
        std::size_t unknownRows{};
        bool fault{};
        SyncAggregate observed{ SyncAggregate::Off };
        SyncAggregate resolved{ SyncAggregate::Off };
    };

    SyncSnapshotSummary SummarizeSyncSnapshot(
        const kotletka::BackendSnapshot& snapshot,
        SyncAggregate previous)
    {
        SyncSnapshotSummary summary;
        for (const kotletka::BackendDongle& dongle : snapshot.dongles)
        {
            if (dongle.readOnly
                || dongle.role != L"CAT")
            {
                continue;
            }
            ++summary.managedRows;
            if (!dongle.hasSyncConfigured)
            {
                ++summary.unknownRows;
            }
            else if (dongle.syncConfigured)
            {
                ++summary.enabledRows;
                if (dongle.syncRuntimeState == L"LOCKED")
                {
                    ++summary.lockedRows;
                }
            }
            else
            {
                ++summary.offRows;
            }
            if (dongle.syncRuntimeState == L"FAULT")
            {
                summary.fault = true;
            }
        }

        if (summary.fault)
        {
            summary.observed = SyncAggregate::Fault;
        }
        else if (summary.managedRows > 0
            && summary.enabledRows == summary.managedRows)
        {
            summary.observed = SyncAggregate::Locked;
        }
        else if (summary.managedRows == 0
            || summary.offRows == summary.managedRows)
        {
            summary.observed = SyncAggregate::Off;
        }
        else
        {
            summary.observed = SyncAggregate::Mixed;
        }

        // Protocol v3 carries persistent configuration even in STARTUP rows.
        // An unknown legacy/incomplete frame is not evidence of a state
        // change, while an explicit configured/off frame is authoritative.
        summary.resolved = !snapshot.complete
                && (summary.managedRows == 0
                    || summary.unknownRows == summary.managedRows)
            ? previous
            : summary.observed;
        return summary;
    }

    void ApplyBackendSnapshot(const kotletka::BackendSnapshot& snapshot)
    {
        if (!snapshot.complete
            && (state.authoritative.completeSnapshotReceived
                || state.authoritative.preservePresentationUntilComplete))
        {
            Audit(
                L"backend.startup_snapshot.discarded",
                {
                    { L"generation", std::to_wstring(snapshot.generation) },
                    { L"reason",
                        state.authoritative.completeSnapshotReceived
                            ? L"complete_snapshot_already_applied"
                            : L"preserve_prior_session_presentation" },
                });
            return;
        }
        if (snapshot.generation <= state.authoritative.snapshotGeneration)
        {
            Audit(
                L"backend.snapshot.discarded",
                {
                    { L"generation", std::to_wstring(snapshot.generation) },
                    { L"accepted_generation", std::to_wstring(
                        state.authoritative.snapshotGeneration) },
                    { L"reason", L"stale_or_duplicate" },
                });
            return;
        }
        const std::wstring selectedKey = (
            state.selectedRow >= 0
            && state.selectedRow < static_cast<int>(state.presentation.dongles.size()))
            ? DongleKey(state.presentation.dongles[static_cast<std::size_t>(state.selectedRow)])
            : L"";

        std::vector<Dongle> incoming;
        incoming.reserve(snapshot.dongles.size());
        for (const kotletka::BackendDongle& item : snapshot.dongles)
        {
            incoming.push_back(ConvertBackendDongle(item));
        }

        ReconcileStableRowOrder(incoming, snapshot.complete);

        std::unordered_map<std::wstring, std::size_t> currentByUid;
        currentByUid.reserve(state.presentation.dongles.size());
        for (std::size_t index = 0;
            index < state.presentation.dongles.size();
            ++index)
        {
            currentByUid.emplace(
                DongleKey(state.presentation.dongles[index]),
                index);
        }
        const double valueTransitionNow = AnimationTimeSeconds();
        for (Dongle& next : incoming)
        {
            const auto current = currentByUid.find(DongleKey(next));
            if (current != currentByUid.end())
            {
                CarrySnapshotAnimationState(
                    state.presentation.dongles[current->second],
                    next,
                    valueTransitionNow);
            }
        }

        std::vector<Dongle> ordered;
        ordered.reserve(incoming.size());
        std::vector<bool> consumed(incoming.size(), false);
        std::unordered_map<std::wstring, std::size_t> incomingByUid;
        incomingByUid.reserve(incoming.size());
        for (std::size_t index = 0; index < incoming.size(); ++index)
        {
            incomingByUid.emplace(DongleKey(incoming[index]), index);
        }
        for (const std::wstring& key : state.stableRowOrder)
        {
            const auto located = incomingByUid.find(key);
            if (located != incomingByUid.end())
            {
                const std::size_t index = located->second;
                if (!consumed[index])
                {
                    ordered.push_back(std::move(incoming[index]));
                    consumed[index] = true;
                }
            }
        }
        for (std::size_t index = 0; index < incoming.size(); ++index)
        {
            if (!consumed[index]) ordered.push_back(std::move(incoming[index]));
        }
        state.presentation.dongles = std::move(ordered);
        RebuildDongleIndex();
        const double motionNow = AnimationTimeSeconds();
        for (Dongle& dongle : state.presentation.dongles)
        {
            const auto motion = state.latestMotionTargetByUid.find(dongle.uid);
            if (motion != state.latestMotionTargetByUid.end())
            {
                SetDongleMotionTarget(dongle, motion->second, motionNow);
            }
        }
        PruneRowBitmapCache();

        // The backend explicitly reported that a PAIR commit had no
        // immediately readable snapshot. This accepted generation is now the
        // authoritative resolution: its SEARCHING/CONNECTED/NONE fields take
        // over from the temporary pending marker.
        state.pending.pairingAwaitingSnapshot.clear();

        // PAIR_ALL is acknowledged immediately, but its radio searches keep
        // running for up to ten seconds. The snapshot is the authoritative
        // lifecycle signal: do not release the toolbar button until the last
        // SEARCHING row has disappeared. A fully successful group may finish
        // earlier than the timeout, which is also a completed operation.
        if (state.pending.pairAllActive
            && !PairAllPending()
            && !AnyPairingInProgress())
        {
            state.pending.pairAllActive = false;
            Audit(
                L"ui.pair_all.completed",
                { { L"generation", std::to_wstring(snapshot.generation) } });
        }
        UpdateSpinnerTimer();

        state.selectedRow = state.presentation.dongles.empty() ? -1 : 0;
        bool selectionPreserved = false;
        if (!selectedKey.empty())
        {
            const auto selected = state.dongleIndexByUid.find(selectedKey);
            if (selected != state.dongleIndexByUid.end()
                && selected->second < state.presentation.dongles.size())
            {
                state.selectedRow = static_cast<int>(selected->second);
                selectionPreserved = true;
            }
        }
        state.authoritative.snapshotGeneration = snapshot.generation;
        state.authoritative.snapshot = snapshot;
        if (snapshot.complete)
        {
            state.authoritative.completeSnapshotReceived = true;
            state.authoritative.preservePresentationUntilComplete = false;
        }
        if (state.backendErrorOperation == L"MONITOR")
        {
            ClearBackendError(L"monitor_recovered");
        }
        const SyncSnapshotSummary sync = SummarizeSyncSnapshot(
            snapshot,
            state.authoritative.syncAggregate);
        state.authoritative.syncAggregate = sync.resolved;
        state.presentation.syncAggregate = state.authoritative.syncAggregate;
        CalculateLayout();
        ClampScroll();
        // A dongle plugged in later gets its row on screen.
        FitWindowHeightToRows();
        if (state.diagnosticsEnabled)
        {
            Audit(
                L"backend.snapshot.applied",
                {
                    { L"generation", std::to_wstring(snapshot.generation) },
                    { L"row_count", std::to_wstring(state.presentation.dongles.size()) },
                    { L"selection_preserved", selectionPreserved ? L"1" : L"0" },
                    { L"snapshot_complete", snapshot.complete ? L"1" : L"0" },
                    { L"sync_observed", std::to_wstring(
                        static_cast<int>(sync.observed)) },
                    { L"sync_aggregate", std::to_wstring(
                        static_cast<int>(state.presentation.syncAggregate)) },
                    { L"sync_enabled_rows", std::to_wstring(sync.enabledRows) },
                    { L"sync_locked_rows", std::to_wstring(sync.lockedRows) },
                    { L"sync_off_rows", std::to_wstring(sync.offRows) },
                    { L"sync_fault", sync.fault ? L"1" : L"0" },
                    { L"connected_receivers", std::to_wstring(
                        std::count_if(
                            state.presentation.dongles.begin(),
                            state.presentation.dongles.end(),
                            [](const Dongle& dongle)
                            {
                                return dongle.trackerConnected;
                            })) },
                });
        }
    }

    void ApplyBackendMotion(const kotletka::BackendMotionBatch& batch)
    {
        const double now = AnimationTimeSeconds();
        bool changed = false;
        for (const kotletka::BackendMotionReading& reading : batch.readings)
        {
            if (reading.target > 0)
            {
                state.latestMotionTargetByUid[reading.uid] = reading.target;
            }
            else
            {
                state.latestMotionTargetByUid.erase(reading.uid);
            }
            const auto found = state.dongleIndexByUid.find(reading.uid);
            if (found == state.dongleIndexByUid.end()
                || found->second >= state.presentation.dongles.size())
            {
                continue;
            }
            changed = SetDongleMotionTarget(
                state.presentation.dongles[found->second],
                reading.target,
                now) || changed;
        }
        if (changed) ScheduleRowAnimationFrame();
    }

    bool ApplyDeferredLiveUpdates()
    {
        if (RowVisualMotionActive()) return false;
        const bool hadBackend = state.hasDeferredBackendSnapshot;
        bool appliedBackend = false;
        if (hadBackend)
        {
            kotletka::BackendSnapshot snapshot =
                std::move(state.deferredBackendSnapshot);
            const bool complete = snapshot.complete;
            state.deferredBackendSnapshot = {};
            state.hasDeferredBackendSnapshot = false;
            if (BackendPayloadAllowed(L"SNAPSHOT"))
            {
                ApplyBackendSnapshot(snapshot);
                appliedBackend = true;
                if (complete)
                {
                    RevealStartupWindow(L"complete_snapshot");
                }
            }
        }

        if (appliedBackend)
        {
            Audit(
                L"backend.live_updates.resumed",
                {
                    { L"backend_snapshot", hadBackend ? L"1" : L"0" },
                });
        }
        return appliedBackend;
    }

    void DrainBackendEvents()
    {
        kotletka::BackendEvent event;
        while (state.backend.TakeEvent(event))
        {
            UpdateRadioDialogEvent(event);
            if (state.diagnosticsEnabled)
            {
                Audit(
                    L"backend.event.received",
                    {
                        { L"kind", event.kind },
                        { L"operation", event.operation },
                        { L"request_id", event.requestId },
                        { L"error_code", event.errorCode },
                        { L"message", event.message },
                        { L"error", event.error ? L"1" : L"0" },
                    });
            }
            if (event.kind == L"READY")
            {
                const bool compatible =
                    event.protocolVersion == kotletka::BackendProtocolVersion
                    && event.firmwareAbi == kotletka::RequiredFirmwareAbi;
                const bool newSession = compatible
                    && BeginBackendSession(event.sessionId);
                SetBackendReady(compatible);
                Audit(
                    L"backend.handshake",
                    {
                        { L"protocol", std::to_wstring(event.protocolVersion) },
                        { L"expected_protocol", std::to_wstring(
                            kotletka::BackendProtocolVersion) },
                        { L"build", event.backendBuild },
                        { L"firmware_abi", std::to_wstring(event.firmwareAbi) },
                        { L"expected_firmware_abi", std::to_wstring(
                            kotletka::RequiredFirmwareAbi) },
                        { L"session_id", event.sessionId },
                        { L"new_session", newSession ? L"1" : L"0" },
                        { L"compatible", compatible ? L"1" : L"0" },
                    });
                if (compatible)
                {
                    if (!state.backendError
                        || state.backendErrorOperation == L"STARTUP"
                        || state.backendErrorOperation == L"BACKEND")
                    {
                        ClearBackendError(L"backend_ready");
                    }
                }
                else
                {
                    SetBackendError(
                        L"STARTUP",
                        L"",
                        L"",
                        L"Incompatible backend or firmware version");
                }
                continue;
            }
            if (event.kind == L"BEGIN")
            {
                const auto pending = FindPendingAction(
                    event.requestId,
                    event.operation);
                if (pending != state.pending.actions.end())
                {
                    pending->begun = true;
                    pending->begunAtMilliseconds = GetTickCount64();
                }
                continue;
            }
            if (event.kind == L"OK")
            {
                const std::wstring deviceKey = PendingDeviceKey(
                    event.requestId,
                    event.operation);
                AuditPendingTerminal(
                    event.requestId,
                    event.operation,
                    L"ok");
                const bool snapshotWasUnavailable =
                    event.message == L"committed_without_snapshot";
                if (event.operation == L"PAIR" && snapshotWasUnavailable)
                {
                    if (!deviceKey.empty())
                    {
                        // This is pending UI state, not device truth. The next
                        // accepted snapshot resolves SEARCHING/CONNECTED/NONE.
                        state.pending.pairingAwaitingSnapshot.insert(deviceKey);
                    }
                }
                else if (event.operation == L"PAIR_ALL"
                    && snapshotWasUnavailable)
                {
                    state.pending.pairAllActive = true;
                }
                else if (event.operation == L"PAIR_ALL"
                    && !AnyPairingInProgress())
                {
                    // The authoritative pre-OK snapshot may contain no
                    // SEARCHING rows when every receiver was already paired
                    // or every start failed independently. Do not leave the
                    // group button busy waiting for a snapshot that will not
                    // change this state.
                    state.pending.pairAllActive = false;
                }
                else if (event.operation == L"UNPAIR_ALL")
                {
                    state.pending.pairAllActive = false;
                }
                if (event.operation == L"APPLY_OPTIMIZATION"
                    || event.operation == L"DISCARD_OPTIMIZATION")
                {
                    state.pending.optimizationWorkflowActive = false;
                }
                if (event.operation == L"APPLY_HOP_PLAN"
                    || event.operation == L"DISCARD_HOP_PLAN")
                {
                    state.pending.hopPlanWorkflowActive = false;
                }
                RemovePending(event.requestId, event.operation);

                if (state.backendError
                    && SameBackendActionScope(
                        state.backendErrorRequestId,
                        state.backendErrorOperation,
                        state.backendErrorDeviceKey,
                        event.requestId,
                        event.operation,
                        deviceKey))
                {
                    ClearBackendError(L"operation_succeeded");
                }
                continue;
            }
            if (event.error)
            {
                const std::wstring deviceKey = PendingDeviceKey(
                    event.requestId,
                    event.operation);
                AuditPendingTerminal(
                    event.requestId,
                    event.operation,
                    L"error");
                if (event.operation == L"PAIR_ALL")
                {
                    state.pending.pairAllActive = false;
                }
                if (event.operation == L"PREVIEW_OPTIMIZATION"
                    || event.operation == L"APPLY_OPTIMIZATION"
                    || event.operation == L"DISCARD_OPTIMIZATION")
                {
                    state.pending.optimizationWorkflowActive = false;
                }
                if (event.operation == L"PREVIEW_HOP_PLAN"
                    || event.operation == L"APPLY_HOP_PLAN"
                    || event.operation == L"DISCARD_HOP_PLAN"
                    || event.operation == L"HOP_PLAN")
                {
                    state.pending.hopPlanWorkflowActive = false;
                    if (event.kind == L"ERROR"
                        && event.operation != L"DISCARD_HOP_PLAN")
                    {
                        // The user asked for this operation in a dialog; a
                        // refusal is answered just as explicitly.
                        state.hopPlanFailureNotice =
                            NormalizeBackendMessage(event.message);
                    }
                }
                if (event.kind == L"CLOSED" || event.kind == L"FATAL")
                {
                    SetBackendReady(false);
                    state.pending.pairAllActive = false;
                    state.pending.optimizationWorkflowActive = false;
                    state.pending.hopPlanWorkflowActive = false;
                    state.pending.pairingAwaitingSnapshot.clear();

                    state.pending.actions.clear();
                    UpdateSpinnerTimer();

                    const bool monitorStalled =
                        event.errorCode == L"MONITOR_STALLED";
                    const bool restartAllowed = monitorStalled
                        && !state.backendWorkspace.empty()
                        && ReserveAutomaticMonitorRestart();
                    bool restarted = false;
                    if (monitorStalled)
                    {
                        // The backend intentionally exits when a Windows HID
                        // call wedges its passive monitor thread. Replace the
                        // process and its HID-owner mutex at most twice per
                        // minute. A permanently broken receiver must not turn
                        // this recovery into an endless process/error loop.
                        state.backend.Stop();
                        if (restartAllowed)
                        {
                            restarted = state.backend.Start(
                                state.window,
                                state.backendWorkspace,
                                AllowDevelopmentBackend(),
                                state.diagnosticsEnabled);
                        }
                    }
                    const std::wstring fatalMessage = monitorStalled
                        ? (restarted
                            ? L"The HID monitor stalled and was restarted automatically"
                            : (restartAllowed
                                ? L"The HID monitor stalled; the backend could not be restarted"
                                : L"The HID monitor stalled again; automatic restart is off. Reconnect the faulty dongle or restart the coordinator"))
                        : event.message;
                    if (monitorStalled && restarted)
                    {
                        SuppressBackendError(
                            L"BACKEND",
                            event.requestId,
                            deviceKey,
                            event.errorCode,
                            fatalMessage,
                            L"automatic_restart_succeeded");
                    }
                    else
                    {
                        // An unrecovered process failure breaks every control
                        // and is therefore one of the few errors that must be
                        // visible to the user.
                        SetBackendError(
                            monitorStalled ? L"BACKEND" : event.operation,
                            event.requestId,
                            deviceKey,
                            fatalMessage);
                    }
                    Audit(
                        L"backend.fatal_handled",
                        {
                            { L"error_code", event.errorCode },
                            { L"restart_requested", restartAllowed ? L"1" : L"0" },
                            { L"restarted", restarted ? L"1" : L"0" },
                            { L"restart_limited",
                                monitorStalled && !restartAllowed ? L"1" : L"0" },
                        });
                }
                else
                {
                    SuppressBackendError(
                        event.operation,
                        event.requestId,
                        deviceKey,
                        event.errorCode,
                        event.message,
                        L"operation_scoped_recoverable_failure");
                    RemovePending(event.requestId, event.operation);

                }
            }
        }
        if (!state.hopPlanFailureNotice.empty())
        {
            // Moved out first: the dialog runs a nested message loop that may
            // drain further backend events through this same function.
            const std::wstring notice = std::move(state.hopPlanFailureNotice);
            state.hopPlanFailureNotice.clear();
            UpdateSpinnerTimer();
            Audit(L"ui.dialog.hop_plan_failure", { { L"message", notice } });
            MessageBoxW(
                state.window,
                notice.c_str(),
                L"CAT hop plan",
                MB_OK | MB_ICONWARNING);
        }
    }

    void ConfirmOptimizationPlan(const kotletka::BackendOptimizationPlan& plan)
    {
        std::wostringstream text;
        text << L"CAT: " << plan.assignments.size() << L"\n"
            << L"STOCK included: " << plan.fixedCount << L"\n"
            << L"Channel matches: " << plan.baselineExactPairs
            << L" → " << plan.optimizedExactPairs << L"\n"
            << L"DeviceIDs to change: " << plan.changedCount << L"\n\n";
        for (const kotletka::BackendPlanAssignment& assignment : plan.assignments)
        {
            text << (assignment.changesIdentity ? L"● " : L"○ ")
                << assignment.serial << L"\n    ";
            for (std::size_t index = 0; index < assignment.channels.size(); ++index)
            {
                if (index != 0) text << L"  ";
                text << (assignment.channels[index] < 10 ? L"0" : L"")
                    << assignment.channels[index];
            }
            text << L"    ·    " << assignment.syncPhaseUs << L" µs\n";
        }
        text << L"\nApply the channels and enable SOF SYNC?";
        const int answer = MessageBoxW(
            state.window,
            text.str().c_str(),
            L"Channel plan",
            MB_YESNO | MB_ICONQUESTION);
        Audit(
            L"ui.dialog.optimization_plan",
            {
                { L"token", plan.token },
                { L"answer", std::to_wstring(answer) },
                { L"assignment_count", std::to_wstring(plan.assignments.size()) },
                { L"changed_count", std::to_wstring(plan.changedCount) },
            });
        if (answer == IDYES)
        {
            if (!SendBackend(L"APPLY_OPTIMIZATION", { plan.token }))
            {
                state.pending.optimizationWorkflowActive = false;
                UpdateSpinnerTimer();
            }
        }
        else
        {
            if (!SendBackend(L"DISCARD_OPTIMIZATION", { plan.token }))
            {
                state.pending.optimizationWorkflowActive = false;
                UpdateSpinnerTimer();
            }
        }
    }

    struct HopPlanPrompt
    {
        std::wstring text;
        // false: nothing would be written, the dialog only informs.
        bool confirm{};
        int writes{};
    };

    std::wstring HopPlanSkipReason(const kotletka::BackendHopPlanRow& row)
    {
        const std::wstring stored = row.hasStoredAnchor
            ? L" (stored anchor " + std::to_wstring(row.storedAnchor)
                + L", left as it is)"
            : std::wstring();
        if (row.state == L"UNSUPPORTED")
        {
            std::wstring firmware;
            const auto found = state.dongleIndexByUid.find(row.uid);
            if (found != state.dongleIndexByUid.end()
                && found->second < state.presentation.dongles.size())
            {
                firmware = state.presentation.dongles[found->second]
                    .firmwareVersion;
            }
            return firmware.empty()
                ? std::wstring(L"no hop plan support")
                : L"no hop plan support (firmware " + firmware
                    + L", 1.3.21 or newer needed)";
        }
        if (row.state == L"NO_SYNC") return L"SYNC is not in LOCK" + stored;
        if (row.state == L"SINGLE")
        {
            return L"the only CAT on " + row.usbDomain
                + L": no plan needed" + stored;
        }
        if (row.state == L"TOO_MANY")
        {
            return L"more than 8 CATs on " + row.usbDomain
                + L": not calculated" + stored;
        }
        if (row.state == L"INVALID_TABLE")
        {
            return L"invalid channel table" + stored;
        }
        if (row.state == L"MEASURING") return L"the anchor is still being measured" + stored;
        return L"state not read" + stored;
    }

    HopPlanPrompt BuildHopPlanPrompt(const kotletka::BackendHopPlan& plan)
    {
        HopPlanPrompt prompt;
        std::wostringstream text;
        text << (plan.clear
            ? L"Clear the CAT hop plan:\n\n"
            : L"CAT hop plan, calculated from the measured anchors:\n\n");
        int kept{};
        for (const kotletka::BackendHopPlanRow& row : plan.rows)
        {
            const bool write = row.action == L"WRITE";
            const bool keep = row.action == L"KEEP";
            if (write) ++prompt.writes;
            if (keep) ++kept;
            text << (write ? L"● " : (keep ? L"○ " : L"– ")) << row.serial
                << L"    ";
            if (!write && !keep)
            {
                text << (plan.clear && row.state == L"NO_SYNC"
                    ? L"SYNC is off: the plan"
                        + (row.hasStoredAnchor
                            ? L" (anchor " + std::to_wstring(row.storedAnchor)
                                + L")"
                            : std::wstring())
                        + L" is left as it is, enable SYNC to clear it"
                    : HopPlanSkipReason(row))
                    << L"\n";
                continue;
            }
            if (plan.clear)
            {
                text << (write
                    ? L"stored anchor " + std::to_wstring(row.storedAnchor)
                        + L" → will be cleared"
                    : std::wstring(row.state == L"UNSUPPORTED"
                        ? L"no hop plan support"
                        : L"no plan"))
                    << L"\n";
                continue;
            }
            text << row.usbDomain;
            if (row.hasPhase) text << L" · " << row.phaseUs << L" µs";
            text << L"    anchor "
                << (row.hasMeasuredAnchor
                    ? std::to_wstring(row.measuredAnchor)
                    : std::wstring(L"—"));
            if (write)
            {
                text << L" → " << row.plannedAnchor << L" (stored: "
                    << (row.hasStoredAnchor
                        ? std::to_wstring(row.storedAnchor)
                        : std::wstring(L"none"))
                    << L")";
            }
            else if (row.state == L"MISMATCH")
            {
                text << L", stored " << row.plannedAnchor
                    << L": turn SYNC off and on";
            }
            else
            {
                text << L", unchanged";
            }
            text << L"\n";
        }
        if (!plan.clear && prompt.writes + kept > 0)
        {
            const auto cost = [&](std::size_t first)
            {
                std::wostringstream line;
                line << plan.baselineCost[first] << L"/"
                    << plan.baselineCost[first + 1] << L"/"
                    << plan.baselineCost[first + 2] << L" → "
                    << plan.plannedCost[first] << L"/"
                    << plan.plannedCost[first + 1] << L"/"
                    << plan.plannedCost[first + 2];
                return line.str();
            };
            text << L"\nChannel overlaps (same / ±1 MHz / ±2 MHz)\n"
                << L"within one phase: " << cost(0) << L"\n"
                << L"between phases: " << cost(3) << L"\n";
        }
        prompt.confirm = prompt.writes > 0;
        if (prompt.confirm)
        {
            text << (plan.clear
                    ? L"\nCATs to clear: "
                    : L"\nCATs to write: ")
                << prompt.writes
                << L". Each of them reboots for about 2 s and its "
                    L"tracker loses the link meanwhile; after the write "
                    L"the result is read back.\n\n"
                << (plan.clear ? L"Clear the plan?" : L"Write the plan?");
        }
        else if (plan.clear)
        {
            text << L"\nThere are no stored plans: nothing to clear.";
        }
        else if (kept > 0)
        {
            text << L"\nThe stored plan already matches the calculation: "
                L"nothing to write.";
        }
        else
        {
            text << L"\nThere are no CATs to calculate a plan for.";
        }
        prompt.text = text.str();
        return prompt;
    }

    void ConfirmHopPlan(const kotletka::BackendHopPlan& plan)
    {
        const HopPlanPrompt prompt = BuildHopPlanPrompt(plan);
        const int answer = MessageBoxW(
            state.window,
            prompt.text.c_str(),
            plan.clear ? L"Clear hop plan" : L"CAT hop plan",
            prompt.confirm
                ? (MB_YESNO | MB_ICONWARNING | MB_DEFBUTTON2)
                : (MB_OK | MB_ICONINFORMATION));
        Audit(
            L"ui.dialog.hop_plan",
            {
                { L"token", plan.token },
                { L"mode", plan.clear ? L"CLEAR" : L"APPLY" },
                { L"answer", std::to_wstring(answer) },
                { L"row_count", std::to_wstring(plan.rows.size()) },
                { L"write_count", std::to_wstring(prompt.writes) },
            });
        const bool apply = prompt.confirm && answer == IDYES;
        if (!SendBackend(
                apply ? L"APPLY_HOP_PLAN" : L"DISCARD_HOP_PLAN",
                { plan.token }))
        {
            state.pending.hopPlanWorkflowActive = false;
            UpdateSpinnerTimer();
        }
    }

#if defined(KOTLETKA_ENABLE_TEST_HOOKS)
    // The preview fleet expressed as the plan the backend would send for it,
    // so the confirmation text can be checked without a modal dialog.
    kotletka::BackendHopPlan PreviewHopPlan(bool clear)
    {
        kotletka::BackendHopPlan plan;
        plan.token = L"TEST";
        plan.clear = clear;
        for (const Dongle& dongle : state.presentation.dongles)
        {
            if (dongle.role != Role::Cat) continue;
            kotletka::BackendHopPlanRow row;
            row.uid = DongleKey(dongle);
            row.serial = dongle.id;
            row.usbDomain = dongle.usb;
            row.hasStoredAnchor = dongle.hopPlanAnchor >= 0;
            row.storedAnchor = std::max(0, dongle.hopPlanAnchor);
            row.state = dongle.hopState;
            if (clear)
            {
                row.action = row.hasStoredAnchor ? L"WRITE" : L"KEEP";
            }
            else
            {
                const bool write = dongle.hopState == L"STALE";
                const bool keep = dongle.hopState == L"APPLIED";
                row.action = write ? L"WRITE" : (keep ? L"KEEP" : L"SKIP");
                row.hasMeasuredAnchor = (write || keep) && dongle.hopAnchor >= 0;
                row.measuredAnchor = std::max(0, dongle.hopAnchor);
                row.hasPlannedAnchor = dongle.hopRecommended >= 0;
                row.plannedAnchor = std::max(0, dongle.hopRecommended);
            }
            if (row.action == L"WRITE") ++plan.writeCount;
            plan.rows.push_back(std::move(row));
        }
        return plan;
    }
#endif

    int CaptionPartAtPoint(const D2D1_POINT_2F& point)
    {
        if (!state.customTitleBar) return -1;
        const float top = IsZoomed(state.window)
            ? 0.0f
            : state.layout.hairline;
        if (point.y < top || point.y >= top + LogicalTitleBarHeight) return -1;

        const float closeLeft = state.layout.width - LogicalCaptionButtonWidth;
        const float maximizeLeft = closeLeft - LogicalCaptionButtonWidth;
        const float minimizeLeft = maximizeLeft - LogicalCaptionButtonWidth;
        const float themeLeft = minimizeLeft - LogicalThemeButtonWidth;
        if (point.x >= closeLeft && point.x < state.layout.width) return 0;
        if (point.x >= maximizeLeft && point.x < closeLeft) return 1;
        if (point.x >= minimizeLeft && point.x < maximizeLeft) return 2;
        const float themeCenterX = (themeLeft + minimizeLeft) * 0.5f;
        const float themeCenterY = top + LogicalTitleBarHeight * 0.5f;
        const float themeDistanceX = point.x - themeCenterX;
        const float themeDistanceY = point.y - themeCenterY;
        if (themeDistanceX * themeDistanceX
                + themeDistanceY * themeDistanceY
            <= LogicalThemeButtonRadius * LogicalThemeButtonRadius)
        {
            return 3;
        }
        return -1;
    }

    void ActivateCaptionPart(int part)
    {
        if (part == 0) PostMessageW(state.window, WM_CLOSE, 0, 0);
        if (part == 1)
        {
            ShowWindow(
                state.window,
                IsZoomed(state.window) ? SW_RESTORE : SW_MAXIMIZE);
        }
        if (part == 2) ShowWindow(state.window, SW_MINIMIZE);
        if (part >= 0)
        {
            Audit(
                L"ui.caption.activate",
                { { L"part", std::to_wstring(part) } });
        }
    }

    void UpdateTitleBarMetrics()
    {
        if (!state.customTitleBar) return;
        RECT client{};
        if (!GetClientRect(state.window, &client)) return;
        const int width = std::max(0L, client.right - client.left);
        const UINT dpi = std::max<UINT>(96, GetDpiForWindow(state.window));
        const bool zoomed = IsZoomed(state.window) != FALSE;
        // Title-bar geometry depends only on width, DPI and maximized state.
        // The Win32 path has no runtime bridge and no non-client region
        // registration; this cache keeps layout diagnostics stable without
        // introducing work into every intermediate resize message.
        if (width == state.titleBarRegionWidth
            && dpi == state.titleBarRegionDpi
            && zoomed == state.titleBarRegionZoomed)
        {
            return;
        }
        const HRESULT result = ConfigureNativeTitleBar(
            state.window,
            &state.titleBarHeight,
            &state.titleBarLeftInset,
            &state.titleBarRightInset);
#if defined(KOTLETKA_ENABLE_TEST_HOOKS)
        ++state.titleBarRegionUpdateCount;
#endif
        // Keep the old cache key after a transient bridge error so the next
        // layout pass retries instead of silently leaving stale hit regions.
        if (SUCCEEDED(result))
        {
            state.titleBarRegionWidth = width;
            state.titleBarRegionDpi = dpi;
            state.titleBarRegionZoomed = zoomed;
        }
    }

    LRESULT CALLBACK DragOverlayWindowProcedure(
        HWND window,
        UINT message,
        WPARAM wParam,
        LPARAM lParam)
    {
        switch (message)
        {
        case WM_NCHITTEST:
            return HTTRANSPARENT;
        case WM_MOUSEACTIVATE:
            return MA_NOACTIVATE;
        case WM_ERASEBKGND:
            return 1;
        case WM_PAINT:
        {
            PAINTSTRUCT paint{};
            BeginPaint(window, &paint);
            EndPaint(window, &paint);
            return 0;
        }
        default:
            return DefWindowProcW(window, message, wParam, lParam);
        }
    }

    void PresentAnimationFrame(HWND window)
    {
        const bool rowMotion = state.dragging || !state.rowAnimations.empty();
        if (rowMotion && PresentDragOverlayFrame())
        {
            return;
        }
        InvalidateRect(window, nullptr, FALSE);
        UpdateWindow(window);
        if (state.dragOverlayVisible)
        {
            HideDragOverlay();
        }
    }

    LRESULT CALLBACK WindowProcedure(HWND window, UINT message, WPARAM wParam, LPARAM lParam)
    {
        switch (message)
        {
        case WM_NCCREATE:
            // CreateWindowEx delivers sizing messages before returning the
            // HWND to wWinMain. Publish it immediately so the first native
            // layout pass never observes a null parent window.
            state.window = window;
            return DefWindowProcW(window, message, wParam, lParam);
        case WM_NCCALCSIZE:
        {
            LONG proposedTop{};
            if (wParam == TRUE)
            {
                proposedTop = reinterpret_cast<NCCALCSIZE_PARAMS*>(lParam)
                    ->rgrc[0].top;
            }
            else
            {
                proposedTop = reinterpret_cast<RECT*>(lParam)->top;
            }

            const LRESULT result = DefWindowProcW(
                window, message, wParam, lParam);
            if (state.customTitleBar && !IsZoomed(window))
            {
                // Keep the side/bottom system frame calculated by Windows,
                // but extend the client through the complete stock caption.
                // The first client pixel is then the Chrome-style top line
                // drawn together with the title bar in Direct2D.
                RECT* rectangle = wParam == TRUE
                    ? &reinterpret_cast<NCCALCSIZE_PARAMS*>(lParam)->rgrc[0]
                    : reinterpret_cast<RECT*>(lParam);
                if (proposedTop < rectangle->bottom)
                {
                    rectangle->top = proposedTop;
                }
            }
            return result;
        }
        case WM_NCHITTEST:
        {
            const LRESULT nativeHit = DefWindowProcW(
                window, message, wParam, lParam);
            if (!state.customTitleBar) return nativeHit;

            // Retain the stock resize hit targets, including corners. This is
            // what preserves native resize, Snap and the DWM resize
            // transaction while the caption itself is drawn in Direct2D.
            switch (nativeHit)
            {
            case HTLEFT:
            case HTRIGHT:
            case HTTOP:
            case HTBOTTOM:
            case HTTOPLEFT:
            case HTTOPRIGHT:
            case HTBOTTOMLEFT:
            case HTBOTTOMRIGHT:
                return nativeHit;
            default:
                break;
            }

            POINT pixels{ GET_X_LPARAM(lParam), GET_Y_LPARAM(lParam) };
            if (!IsZoomed(window))
            {
                RECT windowRectangle{};
                if (GetWindowRect(window, &windowRectangle))
                {
                    const UINT dpi = std::max<UINT>(96, GetDpiForWindow(window));
                    const int resizeX = GetSystemMetricsForDpi(
                            SM_CXSIZEFRAME, dpi)
                        + GetSystemMetricsForDpi(SM_CXPADDEDBORDER, dpi);
                    const int resizeY = GetSystemMetricsForDpi(
                            SM_CYSIZEFRAME, dpi)
                        + GetSystemMetricsForDpi(SM_CXPADDEDBORDER, dpi);
                    const bool topResize = pixels.y >= windowRectangle.top
                        && pixels.y < windowRectangle.top + resizeY;
                    if (topResize)
                    {
                        if (pixels.x < windowRectangle.left + resizeX)
                        {
                            return HTTOPLEFT;
                        }
                        if (pixels.x >= windowRectangle.right - resizeX)
                        {
                            return HTTOPRIGHT;
                        }
                        return HTTOP;
                    }
                }
            }
            if (!ScreenToClient(window, &pixels)) return nativeHit;
            const D2D1_POINT_2F point = D2D1::Point2F(
                ToDip(pixels.x),
                ToDip(pixels.y));
            if (CaptionPartAtPoint(point) >= 0) return HTCLIENT;

            const float titleTop = IsZoomed(window)
                ? 0.0f
                : state.layout.hairline;
            if (point.y >= titleTop
                && point.y < titleTop + LogicalTitleBarHeight)
            {
                return HTCAPTION;
            }
            return HTCLIENT;
        }
        case WM_GETMINMAXINFO:
        {
            auto* information = reinterpret_cast<MINMAXINFO*>(lParam);
            const UINT dpi = IsWindow(window) ? std::max<UINT>(96, GetDpiForWindow(window)) : GetDpiForSystem();
            information->ptMinTrackSize.x = ReferenceClientWidthPixels(LogicalMinimumWidth, dpi);
            information->ptMinTrackSize.y = WindowHeightForRows(MinimumVisibleRows, dpi);
            return 0;
        }
        case WM_SIZE:
            NoteWindowHeight();
            HideDragOverlay();
            ResizeRenderTarget();
            UpdateTitleBarMetrics();
            CalculateLayout();
            ClampScroll();
            InvalidateRect(window, nullptr, FALSE);
            UpdateWindow(window);
            return 0;
        case WM_DPICHANGED:
        {
            state.dpi = HIWORD(wParam);
            const RECT* suggested = reinterpret_cast<const RECT*>(lParam);
            // A new scale is not a new size chosen by the user.
            state.fittingWindowHeight = true;
            SetWindowPos(
                window,
                nullptr,
                suggested->left,
                suggested->top,
                suggested->right - suggested->left,
                suggested->bottom - suggested->top,
                SWP_NOZORDER | SWP_NOACTIVATE);
            state.fittingWindowHeight = false;
            state.fittedWindowHeight = suggested->bottom - suggested->top;
            if (state.target)
            {
                state.target->SetDpi(static_cast<float>(state.dpi), static_cast<float>(state.dpi));
                state.icon.Reset();
                state.panelShadow.Reset();
                CreateIconBitmap();
                CreatePanelShadowBitmap();
            }
            InvalidateRect(window, nullptr, FALSE);
            return 0;
        }
        case WM_DWMCOLORIZATIONCOLORCHANGED:
        case WM_THEMECHANGED:
        case WM_SYSCOLORCHANGE:
        case WM_SETTINGCHANGE:
            RefreshTopBorderColors();
            return DefWindowProcW(window, message, wParam, lParam);
        case WM_NCACTIVATE:
        {
            state.windowActive = LOWORD(wParam) != FALSE;
            InvalidateRect(window, nullptr, FALSE);
            UpdateWindow(window);
            // Update native side/bottom activation without allowing the
            // removed stock caption to paint over our top client pixel.
            const LRESULT result = DefWindowProcW(
                window,
                message,
                wParam,
                static_cast<LPARAM>(-1));
            return result;
        }
        case WM_NCPAINT:
            return DefWindowProcW(window, message, wParam, lParam);
        case WM_ACTIVATE:
            state.windowActive = LOWORD(wParam) != WA_INACTIVE;
            InvalidateRect(window, nullptr, FALSE);
            return DefWindowProcW(window, message, wParam, lParam);
        case WM_MOUSEMOVE:
        {
            if (!state.mouseTracking)
            {
                TRACKMOUSEEVENT tracking{ sizeof(tracking), TME_LEAVE, window, 0 };
                TrackMouseEvent(&tracking);
                state.mouseTracking = true;
            }
            const D2D1_POINT_2F point = MousePoint(lParam);
            if (state.radioDialog.scrollbarDragging)
            {
                if (PointerCaptureOwned(window)) ScrollRadioDialogFromPointer(point.y);
                else state.radioDialog.scrollbarDragging = false;
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            state.pointer = point;
            const int captionPart = CaptionPartAtPoint(point);
            if (captionPart >= 0 || state.pressedCaptionPart >= 0)
            {
                const bool changed = state.hoveredCaptionPart != captionPart;
                state.hoveredCaptionPart = captionPart;
                state.hoveredRow = -1;
                state.hoveredControl = {};
                if (changed) InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            if (state.hoveredCaptionPart >= 0)
            {
                state.hoveredCaptionPart = -1;
                InvalidateRect(window, nullptr, FALSE);
            }
            if (PointerCaptureOwned(window)
                && (wParam & MK_LBUTTON) == 0
                && !state.syntheticDragTransaction
#if defined(KOTLETKA_ENABLE_TEST_HOOKS)
                && !state.testSyntheticLeftButtonDown
#endif
                )
            {
                const bool wasDragging = state.dragging;
                FinishRowDrag(state.dragging, state.dragOriginRow);
                state.rowOrderDirty = false;
                state.dragOriginRow = -1;
                state.dragCandidate = -1;
                state.dragging = false;
                state.syntheticDragTransaction = false;
                state.scrollbarDragging = false;

                state.pressedControl = {};
                EndDragPerformance(wasDragging ? L"buttons_released" : L"capture_released");
                ApplyDeferredLiveUpdates();
                ReleasePointerCapture(window);
            }

            if (state.scrollbarDragging
                && PointerCaptureOwned(window)
                && (wParam & MK_LBUTTON) != 0)
            {
                ScrollTableFromThumb(point.y, state.scrollbarDragOffset);
                state.hoveredRow = -1;
                state.hoveredControl = { Control::ScrollbarThumb };
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }

            if (state.dragCandidate >= 0
                && PointerCaptureOwned(window)
                && (wParam & MK_LBUTTON) != 0)
            {
                const float distanceX = point.x - state.dragStart.x;
                const float distanceY = point.y - state.dragStart.y;
                bool dragStarted = false;
                if (!state.dragging && std::hypot(distanceX, distanceY) >= 5.0f)
                {
                    state.dragging = true;
                    BeginDragPerformance();
                    dragStarted = true;

                }
                if (state.dragging)
                {
                    RecordDragPointerMessage(point);
                    const int targetRow = ReorderTargetRow(point);
                    const bool rowMoved = targetRow >= 0
                        && MoveSelectedRow(targetRow);
                    // Match Web pointer capture: once reordering begins, the
                    // pointer belongs to the drag operation and must not
                    // light up rows or controls underneath it.
                    state.hoveredRow = -1;
                    state.hoveredControl = {};
                    ScheduleRowAnimationFrame();
                    if (dragStarted || rowMoved)
                    {
                        InvalidateRect(window, nullptr, FALSE);
                    }
                    else
                    {
#if defined(KOTLETKA_ENABLE_TEST_HOOKS)
                        ++state.skippedDragMouseMoveCount;
#endif
                    }
                    return 0;
                }
            }

            // Showing the GPU drag-overlay child can enqueue a synthetic
            // WM_MOUSEMOVE whose wParam does not carry MK_LBUTTON. The drag
            // transaction still owns the pointer (and synthetic tests keep
            // their declared button state separately), so that incidental
            // message must not restore hover on a row underneath the cursor.
            if (state.dragging)
            {
                state.hoveredRow = -1;
                state.hoveredControl = {};
                return 0;
            }

            const HitResult hit = HitTestUi(point);
            const bool overScrollbar = hit.control == Control::ScrollbarThumb
                || hit.control == Control::ScrollbarTrack;
            // The modal dialog owns the pointer: no table row lights up
            // underneath its backdrop.
            const int pointerRow = overScrollbar || state.radioDialog.open
                ? -1
                : RowAtPoint(point);
            // While a control is held, no other row answers the pointer.
            const int row = state.pressedControl.control == Control::None
                    || pointerRow == state.pressedControl.row
                ? pointerRow
                : -1;
            const bool inside = state.pressedControl.control != Control::None
                && SameHit(hit, state.pressedControl);
            const bool changed = row != state.hoveredRow || !SameHit(hit, state.hoveredControl)
                || inside != state.pressedInside;
            state.pressedInside = inside;
            state.hoveredRow = row;
            state.hoveredControl = hit;
            if (changed || state.dragging) InvalidateRect(window, nullptr, FALSE);
            return 0;
        }
        case WM_MOUSELEAVE:
            state.mouseTracking = false;
            state.hoveredCaptionPart = -1;
            state.hoveredRow = -1;
            state.hoveredControl = {};
            InvalidateRect(window, nullptr, FALSE);
            return 0;
        case WM_LBUTTONDBLCLK:
        case WM_LBUTTONDOWN:
        {
            const D2D1_POINT_2F point = MousePoint(lParam);
            const int captionPart = CaptionPartAtPoint(point);
            if (captionPart >= 0)
            {
                state.hoveredCaptionPart = captionPart;
                state.pressedCaptionPart = captionPart;
                AcquirePointerCapture(window);
                if (captionPart == 3)
                {
                    // Theme switching is reversible and has no destructive
                    // side effect, so respond on press instead of waiting for
                    // button release. This removes the remaining click-latency
                    // while ordinary caption controls keep native semantics.
                    ToggleTheme();
                }
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            const HitResult hit = HitTestUi(point);
            if (hit.control == Control::RadioScroll)
            {
                const auto thumb = RadioDialogThumb();
                state.radioDialog.scrollbarDragOffset = point.y >= thumb.top && point.y < thumb.bottom
                    ? point.y - thumb.top : Height(thumb) * 0.5f;
                state.radioDialog.scrollbarDragging = true;
                AcquirePointerCapture(window);
                ScrollRadioDialogFromPointer(point.y);
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            const bool blocked = ActionBlocked(hit);
            AuditUiEvent(
                L"pointer.down",
                hit,
                point,
                blocked ? L"blocked" : L"");
            if (blocked)
            {
                if (hit.control == Control::RowAction)
                {
                    SelectRow(hit.row);
                }
                state.pressedControl = {};
                state.dragCandidate = -1;
                state.dragging = false;
                state.pointer = point;
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            const bool wasSelectedRow = hit.control == Control::Row
                && hit.row == state.selectedRow;

            if (hit.control == Control::ScrollbarThumb)
            {
                const ScrollbarGeometry geometry = TableScrollbarGeometry();
                state.scrollbarDragging = true;
                state.scrollbarDragOffset = point.y - geometry.thumb.top;
                state.pressedControl = hit;
                AcquirePointerCapture(window);
                SetFocus(window);
                return 0;
            }
            if (hit.control == Control::ScrollbarTrack)
            {
                const ScrollbarGeometry geometry = TableScrollbarGeometry();
                ScrollTableFromThumb(point.y, Height(geometry.thumb) * 0.5f);
                SetFocus(window);
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            if (hit.control == Control::Row || hit.control == Control::RowAction)
            {
                SelectRow(hit.row);
            }

            state.pressedControl = hit;
            state.pressedInside = true;
            state.dragStart = point;
            state.pointer = point;
            state.dragCandidate = wasSelectedRow ? hit.row : -1;
            state.dragging = false;
            state.syntheticDragTransaction = false;
            state.rowOrderDirty = false;
            state.dragOriginRow = state.dragCandidate;
            if (hit.control != Control::None)
            {
                AcquirePointerCapture(window);
                SetFocus(window);
            }
            InvalidateRect(window, nullptr, FALSE);
            return 0;
        }
        case WM_LBUTTONUP:
        {
            const D2D1_POINT_2F point = MousePoint(lParam);
            if (state.radioDialog.scrollbarDragging)
            {
                state.radioDialog.scrollbarDragging = false;
                state.hoveredControl = HitTestUi(point);
                ReleasePointerCapture(window);
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            if (state.pressedCaptionPart >= 0)
            {
                const int pressedPart = state.pressedCaptionPart;
                const int releasedPart = CaptionPartAtPoint(point);
                state.pressedCaptionPart = -1;
                state.hoveredCaptionPart = releasedPart;
                ReleasePointerCapture(window);
                InvalidateRect(window, nullptr, FALSE);
                if (releasedPart == pressedPart && pressedPart != 3)
                {
                    ActivateCaptionPart(pressedPart);
                }
                return 0;
            }
            const HitResult released = HitTestUi(point);
            const bool wasDragging = state.dragging;
            const int dragOriginRow = state.dragOriginRow;
            const HitResult pressed = state.pressedControl;
            AuditUiEvent(
                L"pointer.up",
                released,
                point,
                wasDragging ? L"drag" : L"click");
            FinishRowDrag(wasDragging, dragOriginRow);
            state.dragCandidate = -1;
            state.dragging = false;
            state.syntheticDragTransaction = false;
            // A thumb drag can end anywhere; do not leave the thumb lit.
            if (state.scrollbarDragging) state.hoveredControl = released;
            state.scrollbarDragging = false;

            state.rowOrderDirty = false;
            state.dragOriginRow = -1;
            state.pressedControl = {};
            EndDragPerformance(wasDragging ? L"pointer_up" : L"click");
            ApplyDeferredLiveUpdates();
            ReleasePointerCapture(window);
            if (!wasDragging && SameHit(pressed, released))
            {
                Activate(released);
            }
            InvalidateRect(window, nullptr, FALSE);
            return 0;
        }
        case WM_CAPTURECHANGED:
        {
#if defined(KOTLETKA_ENABLE_TEST_HOOKS)
            if (state.testHooks && state.testSyntheticCaptureOwned)
            {
                // A background synthetic test does not own the process-wide
                // physical capture. Ignore an unrelated foreground capture
                // change until its explicit WM_LBUTTONUP closes the gesture.
                return 0;
            }
#endif
            const bool wasDragging = state.dragging;
            FinishRowDrag(state.dragging, state.dragOriginRow);
            state.pressedCaptionPart = -1;
            state.radioDialog.scrollbarDragging = false;
            state.dragCandidate = -1;
            state.dragging = false;
            state.syntheticDragTransaction = false;
            state.scrollbarDragging = false;

            state.rowOrderDirty = false;
            state.dragOriginRow = -1;
            state.pressedControl = {};
            EndDragPerformance(wasDragging ? L"capture_changed" : L"capture_idle");
            ApplyDeferredLiveUpdates();
            InvalidateRect(window, nullptr, FALSE);
            return 0;
        }
        case WM_MOUSEWHEEL:
        {
            const int delta = GET_WHEEL_DELTA_WPARAM(wParam);
            if (state.radioDialog.open)
            {
                // Two rows per notch; the list also scrolls while read-only.
                state.radioDialog.scroll -= static_cast<float>(delta) / WHEEL_DELTA
                    * 2.0f * RadioRowHeight;
                ClampRadioDialogScroll();
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            POINT pixels{ GET_X_LPARAM(lParam), GET_Y_LPARAM(lParam) };
            ScreenToClient(window, &pixels);
            const D2D1_POINT_2F point = D2D1::Point2F(
                ToDip(pixels.x),
                ToDip(pixels.y));

            const auto scrollbar = TableScrollbarGeometry();
            if (!Contains(state.layout.table, point)
                && !(scrollbar.visible && Contains(scrollbar.hitTrack, point)))
            {
                return DefWindowProcW(window, message, wParam, lParam);
            }
            state.tableScrollOffset -= static_cast<float>(delta)
                / static_cast<float>(WHEEL_DELTA) * 100.0f;
            ClampTableScrollOffset();
            InvalidateRect(window, nullptr, FALSE);
            return 0;
        }
        case WM_TIMER:
        {
            if (wParam == StartupRevealTimerId)
            {
                RevealStartupWindow(L"timeout");
                return 0;
            }
            if (wParam == SpinnerTimerId)
            {
                CheckPendingActionWatchdog();
                AdvanceRadioOperation();
                if (!SpinnerRequired())
                {
                    KillTimer(window, SpinnerTimerId);
                    state.spinnerTimerRunning = false;
                }
                // Frames on the display clock already draw the spinner.
                if (!AnimationFramesActive()) InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            if (wParam != AnimationTimerId)
            {
                return DefWindowProcW(window, message, wParam, lParam);
            }
            state.profileAnimationFrameRender = state.dragPerformanceActive;
            RefreshCapturedDragPointer();
            AdvanceAnimationFrame();
            ApplyDeferredLiveUpdates();
            PresentAnimationFrame(window);
            state.profileAnimationFrameRender = false;
            if (!AnimationFramesActive())
            {
                KillTimer(window, AnimationTimerId);
                state.animationFallbackTimerRunning = false;
            }
            UpdateAnimationUiPriority();
            return 0;
        }
        case AnimationFrameMessage:
        {
            InterlockedExchange(&state.animationFramePending, 0);
            CaptureAnimationFrameDispatchProfile();
            state.profileAnimationFrameRender = state.dragPerformanceActive;
            RefreshCapturedDragPointer();
            AdvanceAnimationFrame();
            ApplyDeferredLiveUpdates();
            PresentAnimationFrame(window);
            state.profileAnimationFrameRender = false;
            ScheduleRowAnimationFrame();
            UpdateAnimationUiPriority();
            return 0;
        }
        case WM_KEYDOWN:
            if (state.radioDialog.open)
            {
                RadioDialogKey(wParam);
                return 0;
            }
            if (wParam == VK_ESCAPE)
            {
                if (state.backendError)
                {
                    ClearBackendError(L"escape");
                    return 0;
                }
                const bool wasDragging = state.dragging;
                FinishRowDrag(state.dragging, state.dragOriginRow);

                state.dragCandidate = -1;
                state.dragging = false;
                state.syntheticDragTransaction = false;
                state.scrollbarDragging = false;

                state.rowOrderDirty = false;
                state.dragOriginRow = -1;
                EndDragPerformance(wasDragging ? L"escape" : L"escape_idle");
                ApplyDeferredLiveUpdates();
                ReleasePointerCapture(window);
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            if (wParam == VK_HOME
                || wParam == VK_END
                || wParam == VK_PRIOR
                || wParam == VK_NEXT)
            {
                const float page = std::max(
                    state.layout.rowHeight,
                    Height(TableBodyViewport()) - state.layout.rowHeight);
                if (wParam == VK_HOME) state.tableScrollOffset = 0.0f;
                if (wParam == VK_END) state.tableScrollOffset = MaximumTableScrollOffset();
                if (wParam == VK_PRIOR) state.tableScrollOffset -= page;
                if (wParam == VK_NEXT) state.tableScrollOffset += page;
                ClampTableScrollOffset();
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            if (wParam == VK_UP || wParam == VK_DOWN)
            {
                if (state.presentation.dongles.empty()) return 0;
                const int direction = wParam == VK_UP ? -1 : 1;
                SelectRow(std::clamp(
                    state.selectedRow + direction,
                    0,
                    static_cast<int>(state.presentation.dongles.size()) - 1));
                EnsureRowVisible(state.selectedRow);
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            return DefWindowProcW(window, message, wParam, lParam);
        case WM_ERASEBKGND:
            // Direct2D clears every complete frame. RETAIN_CONTENTS protects
            // the last presented surface while a resized frame is prepared;
            // mixing a GDI erase into the same HWND does not affect that
            // surface and only adds another asynchronous paint path.
            return 1;
        case WM_PAINT:
        {
            PAINTSTRUCT paint{};
            BeginPaint(window, &paint);
            // Keep the proven full HWND present path for this first cache
            // candidate. Dirty-region presentation is a separate experiment:
            // PrintWindow and some DWM paths do not preserve an unpainted
            // region consistently during interactive movement.
            const HRESULT result = Render();
            EndPaint(window, &paint);
            if (result == D2DERR_RECREATE_TARGET)
            {
                // EndPaint validates the current update region. Request the
                // replacement target's first frame only after that completes.
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            if (FAILED(result))
            {
                wchar_t failureTitle[96]{};
                swprintf_s(
                    failureTitle,
                    L"Kotletka Direct2D render error 0x%08X",
                    static_cast<unsigned int>(result));
                SetWindowTextW(window, failureTitle);
                Audit(
                    L"render.error",
                    { { L"hresult", std::to_wstring(static_cast<long long>(result)) } });
            }
            return 0;
        }
#if defined(KOTLETKA_ENABLE_TEST_HOOKS)
        case TestPointerMessage:
        {
            if (!state.testHooks) return 0;
            if (wParam == 1)
            {
                const D2D1_POINT_2F point = D2D1::Point2F(
                    static_cast<float>(GET_X_LPARAM(lParam)),
                    static_cast<float>(GET_Y_LPARAM(lParam)));
                const HitResult hit = HitTestUi(point);
                state.pointer = point;
                state.hoveredControl = hit;
                if (hit.control == Control::Row || hit.control == Control::RowAction)
                {
                    SelectRow(hit.row);
                }
                else
                {
                    Activate(hit);
                }
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            if (wParam == 2)
            {
                const int row = static_cast<int>(lParam);
                SelectRow(row);
                state.dragCandidate = row;
                state.dragOriginRow = row;
                state.dragging = true;
                state.syntheticDragTransaction = true;
                BeginDragPerformance();
                state.rowOrderDirty = false;
                AcquirePointerCapture(window);
                return 0;
            }
            if (wParam == 3)
            {
                MoveSelectedRow(static_cast<int>(lParam));
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            if (wParam == 4)
            {
                const bool wasDragging = state.dragging;
                FinishRowDrag(state.dragging, state.dragOriginRow);
                state.dragCandidate = -1;
                state.dragging = false;
                state.syntheticDragTransaction = false;
                state.rowOrderDirty = false;
                state.dragOriginRow = -1;
                EndDragPerformance(wasDragging ? L"test_release" : L"test_idle");
                ApplyDeferredLiveUpdates();
                ReleasePointerCapture(window);
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            if (wParam == 5 && state.previewMode && !state.presentation.dongles.empty())
            {
                const std::size_t requested = static_cast<std::size_t>(
                    std::clamp<int>(static_cast<int>(lParam), 1, 64));
                const std::vector<Dongle> originals = state.presentation.dongles;
                while (state.presentation.dongles.size() < requested)
                {
                    const std::size_t index = state.presentation.dongles.size();
                    Dongle clone = originals[index % originals.size()];
                    const std::wstring suffix = L"-TEST-" + std::to_wstring(index);
                    clone.uid += suffix;
                    clone.id += suffix;
                    state.presentation.dongles.push_back(std::move(clone));
                }
                if (state.presentation.dongles.size() > requested)
                {
                    state.presentation.dongles.resize(requested);
                }
                RebuildDongleIndex();
                state.selectedRow = std::clamp(
                    state.selectedRow,
                    0,
                    static_cast<int>(state.presentation.dongles.size()) - 1);
                PruneRowBitmapCache();
                CalculateLayout();
                ClampTableScrollOffset();
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            if ((wParam == 6 || wParam == 7)
                && state.previewMode
                && state.selectedRow >= 0
                && state.selectedRow < static_cast<int>(state.presentation.dongles.size()))
            {
                Dongle& selected = state.presentation.dongles[
                    static_cast<std::size_t>(state.selectedRow)];
                SetDongleMotionTarget(
                    selected,
                    wParam == 6
                        ? std::clamp<int>(static_cast<int>(lParam), 0, 1000)
                        : 0,
                    AnimationTimeSeconds());
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            if (wParam == 8 && state.previewMode)
            {
                // Deterministic regression hook: emulate a short UI-thread
                // interruption so tests can prove that a FLIP row does not
                // consume the whole wall-clock gap in one presented frame.
                Sleep(static_cast<DWORD>(std::clamp<LONG_PTR>(
                    lParam,
                    0,
                    500)));
                return 0;
            }
            if (wParam == 9
                && state.previewMode
                && state.selectedRow >= 0
                && state.selectedRow < static_cast<int>(state.presentation.dongles.size()))
            {
                Dongle& selected = state.presentation.dongles[
                    static_cast<std::size_t>(state.selectedRow)];
                const double fraction = std::clamp(
                    static_cast<double>(lParam) / 1000.0,
                    0.0,
                    1.0);
                AdvanceDongleMotionInterpolation(
                    selected,
                    selected.motionInterpolationStartedAt
                        + MotionInterpolationDurationSeconds * fraction);
                UpdateAnimationUiPriority();
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            if (wParam == 10 && state.previewMode)
            {
                const bool active = lParam != 0;
                for (Dongle& dongle : state.presentation.dongles)
                {
                    dongle.pairing = false;
                }
                if (active)
                {
                    const auto found = std::find_if(
                        state.presentation.dongles.begin(),
                        state.presentation.dongles.end(),
                        [](const Dongle& dongle)
                        {
                            return dongle.tracker.empty();
                        });
                    if (found != state.presentation.dongles.end())
                    {
                        found->pairing = true;
                    }
                }
                UpdateSpinnerTimer();
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            if (wParam == 11 && state.previewMode)
            {
                constexpr wchar_t TestRequestId[] = L"TEST-SYNC-PENDING";
                state.pending.actions.erase(
                    std::remove_if(
                        state.pending.actions.begin(),
                        state.pending.actions.end(),
                        [](const PendingAction& action)
                        {
                            return action.requestId == L"TEST-SYNC-PENDING";
                        }),
                    state.pending.actions.end());
                if (lParam != 0)
                {
                    PendingAction pending;
                    pending.requestId = TestRequestId;
                    pending.operation = L"SYNC_ON";
                    pending.queuedAtMilliseconds = GetTickCount64();
                    pending.eligibleAtMilliseconds =
                        pending.queuedAtMilliseconds;
                    CapturePendingPresentation(pending);
                    state.pending.actions.push_back(std::move(pending));
                }
                UpdateSpinnerTimer();
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            if (wParam == 12 && state.previewMode)
            {
                const bool active = lParam != 0;
                state.pending.pairAllActive = active;
                for (Dongle& dongle : state.presentation.dongles)
                {
                    if (dongle.tracker.empty())
                    {
                        dongle.pairing = active;
                    }
                }
                UpdateSpinnerTimer();
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            if (wParam == 33 && state.previewMode)
            {
                state.pending.hopPlanWorkflowActive = lParam != 0;
                UpdateSpinnerTimer();
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            if (wParam == 34 && state.previewMode)
            {
                const HopPlanPrompt prompt = BuildHopPlanPrompt(
                    PreviewHopPlan(lParam != 0));
                state.testHopPlanPrompt = prompt.text;
                state.testHopPlanConfirm = prompt.confirm;
                state.testHopPlanWrites = prompt.writes;
                return 0;
            }
            if (wParam == 13 && state.previewMode)
            {
                SetBackendError(
                    L"TEST_ERROR",
                    L"TEST-REQUEST",
                    L"TEST-DEVICE",
                    L"ValueError: A very long diagnostic message that "
                    L"has to wrap inside the notice, must never run "
                    L"past its edges and has to close correctly when "
                    L"the user closes it or when its time runs out");
                return 0;
            }
            if (wParam == 14
                && state.previewMode
                && state.selectedRow >= 0
                && state.selectedRow < static_cast<int>(state.presentation.dongles.size()))
            {

                Dongle& selected = state.presentation.dongles[
                    static_cast<std::size_t>(state.selectedRow)];
                const bool connected = lParam != 0;
                const double now = AnimationTimeSeconds();

                selected.previousTracker = connected
                    ? L""
                    : (selected.tracker.empty()
                        ? L"LHR-BEFORE00"
                        : selected.tracker);
                selected.tracker = connected
                    ? L"LHR-AN1M4710"
                    : L"";
                selected.trackerConnected = connected;
                selected.inactive = !connected;
                selected.trackerTransitionStartedAt = now;
                selected.trackerTransitionAnimating = true;
                selected.trackerTransitionHoldsActionBusy = true;

                selected.previousSync = selected.sync;
                selected.sync = connected ? L"750" : L"—";
                selected.syncTransitionStartedAt = now;
                selected.syncTransitionAnimating =
                    selected.previousSync != selected.sync;

                selected.previousStatus = CurrentStatusVisual(selected);
                selected.previousStatus.inactive = connected;
                selected.statusTransitionStartedAt = now;
                selected.statusTransitionAnimating = true;

                for (std::size_t index = 0;
                     index < selected.channels.size();
                     ++index)
                {
                    Channel& channel = selected.channels[index];
                    channel.previousFrequency = channel.frequency;
                    channel.previousRssi = channel.rssi;
                    channel.previousHasRssi = channel.hasRssi;
                    channel.hasRssi = connected;
                    if (connected)
                    {
                        channel.rssi = -48 - static_cast<int>(index);
                    }
                    channel.valueTransitionStartedAt = now;
                    channel.valueTransitionAnimating = true;
                }
                UpdateSpinnerTimer();
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            if (wParam == 15)
            {
                state.testSyntheticLeftButtonDown = lParam != 0;
                return 0;
            }
            if (wParam == 16
                && state.previewMode
                && state.selectedRow >= 0
                && state.selectedRow < static_cast<int>(state.presentation.dongles.size()))
            {
                Dongle& selected = state.presentation.dongles[
                    static_cast<std::size_t>(state.selectedRow)];
                state.pending.actions.erase(
                    std::remove_if(
                        state.pending.actions.begin(),
                        state.pending.actions.end(),
                        [](const PendingAction& action)
                        {
                            return action.requestId == L"TEST-UNPAIR-PENDING";
                        }),
                    state.pending.actions.end());
                PendingAction pending;
                pending.requestId = L"TEST-UNPAIR-PENDING";
                pending.operation = L"UNPAIR";
                pending.deviceKey = DongleKey(selected);
                pending.queuedAtMilliseconds = GetTickCount64();
                pending.eligibleAtMilliseconds = pending.queuedAtMilliseconds;
                CapturePendingPresentation(pending);
                state.pending.actions.push_back(std::move(pending));
                UpdateSpinnerTimer();
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            if (wParam == 17 && state.previewMode)
            {
                RemovePending(L"TEST-UNPAIR-PENDING", L"UNPAIR");
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            if (wParam == 18
                && state.previewMode
                && state.selectedRow >= 0
                && state.selectedRow < static_cast<int>(state.presentation.dongles.size()))
            {
                Dongle current = state.presentation.dongles[
                    static_cast<std::size_t>(state.selectedRow)];
                Dongle next = current;
                for (Channel& channel : next.channels)
                {
                    channel.rssi -= 3;
                    channel.valueTransitionAnimating = false;
                }
                CarrySnapshotAnimationState(
                    current,
                    next,
                    AnimationTimeSeconds());
                state.presentation.dongles[static_cast<std::size_t>(state.selectedRow)] =
                    std::move(next);
                UpdateSpinnerTimer();
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            if (wParam == 19
                && state.previewMode
                && state.selectedRow >= 0
                && state.selectedRow < static_cast<int>(state.presentation.dongles.size()))
            {
                Dongle& selected = state.presentation.dongles[
                    static_cast<std::size_t>(state.selectedRow)];
                selected.tracker.clear();
                selected.previousTracker.clear();
                selected.trackerTransitionAnimating = false;
                selected.trackerConnected = false;
                selected.pairing = true;
                ApplyTrackerPresentationForTest(
                    selected,
                    L"Connecting");
                const double startedAt = selected.trackerTransitionStartedAt;
                ApplyTrackerPresentationForTest(
                    selected,
                    L"LHR-1234ABCD");
                state.trackerRetargetClockChanged =
                    selected.trackerTransitionStartedAt != startedAt;
                UpdateSpinnerTimer();
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            if (wParam == 20 && state.previewMode)
            {
                switch (static_cast<int>(lParam))
                {
                case 0: state.presentation.syncAggregate = SyncAggregate::Off; break;
                case 2: state.presentation.syncAggregate = SyncAggregate::Mixed; break;
                case 3: state.presentation.syncAggregate = SyncAggregate::Fault; break;
                default: state.presentation.syncAggregate = SyncAggregate::Locked; break;
                }
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            if (wParam == 25 && state.previewMode)
            {
                kotletka::BackendSnapshot partial;
                partial.complete = false;
                const SyncSnapshotSummary sync = SummarizeSyncSnapshot(
                    partial,
                    state.presentation.syncAggregate);
                state.presentation.syncAggregate = sync.resolved;
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            if (wParam == 26 && state.previewMode)
            {
                kotletka::BackendSnapshot transitional;
                transitional.complete = true;
                kotletka::BackendDongle dongle;
                dongle.role = L"CAT";
                dongle.syncConfigured = true;
                dongle.hasSyncConfigured = true;
                dongle.syncRuntimeState =
                    lParam == 0 ? L"ACQUIRING" : L"MEASURING";
                dongle.hasSyncPhase = lParam == 0;
                transitional.dongles.push_back(std::move(dongle));
                const SyncSnapshotSummary sync = SummarizeSyncSnapshot(
                    transitional,
                    state.presentation.syncAggregate);
                state.presentation.syncAggregate = sync.resolved;
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            if (wParam == 27 && state.previewMode)
            {
                state.pending.actions.clear();
                if (lParam != 0)
                {
                    state.presentation.syncAggregate = SyncAggregate::Locked;

                    PendingAction first;
                    first.requestId = L"TEST-QUEUE-FIRST";
                    first.operation = L"SYNC_OFF";
                    first.queuedAtMilliseconds = GetTickCount64();
                    first.eligibleAtMilliseconds =
                        first.queuedAtMilliseconds;
                    CapturePendingPresentation(first);
                    state.pending.actions.push_back(std::move(first));

                    PendingAction second;
                    second.requestId = L"TEST-QUEUE-SECOND";
                    second.operation = L"UNPAIR_ALL";
                    second.queuedAtMilliseconds = GetTickCount64();
                    CapturePendingPresentation(second);
                    state.pending.actions.push_back(std::move(second));

                    // Simulate the complete snapshot committed by the first
                    // command immediately before its terminal record.
                    state.presentation.syncAggregate = SyncAggregate::Off;
                    RemovePending(L"TEST-QUEUE-FIRST", L"SYNC_OFF");
                }
                UpdateSpinnerTimer();
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            if (wParam == 28 && state.previewMode)
            {
                const std::uint64_t generation =
                    static_cast<std::uint64_t>(lParam) & 0xFFFFULL;
                if (generation == 0)
                {
                    state.authoritative = {};
                    state.presentation.syncAggregate = SyncAggregate::Off;
                    return 0;
                }
                const int trackerState =
                    (static_cast<int>(lParam) >> 16) & 0x3;
                const bool syncConfigured =
                    (static_cast<int>(lParam) & (1 << 18)) != 0;
                kotletka::BackendSnapshot synthetic;
                synthetic.generation = generation;
                synthetic.complete =
                    (static_cast<std::uint64_t>(lParam) & (1ULL << 19)) == 0;
                kotletka::BackendDongle dongle;
                dongle.uid = L"MODEL-CAT";
                dongle.serial = L"MODEL-CAT";
                dongle.role = L"CAT";
                dongle.board = L"BARE";
                for (std::size_t index = 0; index < dongle.channels.size(); ++index)
                {
                    dongle.channels[index].frequency =
                        static_cast<int>(index) + 1;
                }
                dongle.hasSyncConfigured = true;
                dongle.syncConfigured = syncConfigured;
                dongle.syncRuntimeState =
                    syncConfigured ? L"LOCKED" : L"OFF";
                dongle.hasSyncPhase = syncConfigured;
                dongle.syncPhaseUs = syncConfigured ? 750 : 0;
                switch (trackerState)
                {
                case 1:
                    dongle.trackerLink = L"CONNECTED";
                    dongle.trackerIdentity = L"PENDING";
                    break;
                case 2:
                    dongle.trackerLink = L"CONNECTED";
                    dongle.trackerIdentity = L"KNOWN";
                    dongle.trackerSerial = L"LHR-1234ABCD";
                    break;
                case 3:
                    dongle.trackerLink = L"CONNECTED";
                    dongle.trackerIdentity = L"FAILED";
                    dongle.trackerIdentityError = L"synthetic failure";
                    break;
                default:
                    dongle.trackerLink = L"DISCONNECTED";
                    dongle.trackerIdentity = L"NONE";
                    break;
                }
                if (!synthetic.complete)
                {
                    dongle.hasSyncConfigured = false;
                    dongle.syncRuntimeState = L"UNKNOWN";
                    dongle.hasSyncPhase = false;
                    dongle.trackerLink = L"UNKNOWN";
                    dongle.trackerIdentity = L"UNKNOWN";
                    dongle.trackerSerial.clear();
                    dongle.trackerIdentityError.clear();
                }
                synthetic.dongles.push_back(std::move(dongle));
                ApplyBackendSnapshot(synthetic);
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            if (wParam == 29 && state.previewMode)
            {
                BeginBackendSession(
                    L"TEST-SESSION-" + std::to_wstring(lParam));
                return 0;
            }
            if (wParam == 30 && state.previewMode)
            {
                constexpr wchar_t RequestId[] = L"MODEL-PENDING";
                if (lParam == 0)
                {
                    state.pending.actions.clear();
                }
                else if (lParam == 1
                    && FindPendingAction(RequestId, L"UNPAIR")
                        == state.pending.actions.end()
                    && !state.presentation.dongles.empty())
                {
                    PendingAction pending;
                    pending.requestId = RequestId;
                    pending.operation = L"UNPAIR";
                    pending.deviceKey = DongleKey(
                        state.presentation.dongles.front());
                    pending.queuedAtMilliseconds = GetTickCount64();
                    pending.eligibleAtMilliseconds =
                        pending.queuedAtMilliseconds;
                    pending.begun = true;
                    pending.begunAtMilliseconds =
                        pending.queuedAtMilliseconds;
                    CapturePendingPresentation(pending);
                    state.pending.actions.push_back(std::move(pending));
                }
                else
                {
                    // Both OK and recoverable ERROR terminate the correlated
                    // operation without carrying device state of their own.
                    RemovePending(RequestId, L"UNPAIR");
                }
                UpdateSpinnerTimer();
                return 0;
            }
            if (wParam == 31
                && state.previewMode
                && !state.presentation.dongles.empty())
            {
                const std::wstring key = DongleKey(
                    state.presentation.dongles.front());
                if (lParam != 0)
                {
                    state.pending.pairingAwaitingSnapshot.insert(key);
                }
                else
                {
                    state.pending.pairingAwaitingSnapshot.erase(key);
                }
                UpdateSpinnerTimer();
                return 0;
            }
            if (wParam == 32 && state.previewMode)
            {
                const auto applyRows = [](std::initializer_list<const wchar_t*> keys)
                {
                    kotletka::BackendSnapshot snapshot;
                    snapshot.generation = state.authoritative.snapshotGeneration + 1;
                    snapshot.complete = true;
                    for (const wchar_t* key : keys)
                    {
                        kotletka::BackendDongle dongle;
                        dongle.uid = key;
                        dongle.serial = key;
                        dongle.role = L"CAT";
                        dongle.board = L"BARE";
                        dongle.hasSyncConfigured = true;
                        dongle.syncRuntimeState = L"OFF";
                        dongle.trackerLink = L"DISCONNECTED";
                        dongle.trackerIdentity = L"NONE";
                        snapshot.dongles.push_back(std::move(dongle));
                    }
                    ApplyBackendSnapshot(snapshot);
                };
                switch (static_cast<int>(lParam))
                {
                case 0:
                    state.pending.actions.erase(
                        std::remove_if(
                            state.pending.actions.begin(),
                            state.pending.actions.end(),
                            [](const PendingAction& action)
                            {
                                return action.requestId == L"TEST-ROW-ORDER";
                            }),
                        state.pending.actions.end());
                    state.authoritative = {};
                    state.stableRowOrder.clear();
                    state.stableRowOrderInitializedFromComplete = false;
                    applyRows({ L"ORDER-A", L"ORDER-B", L"ORDER-C" });
                    break;
                case 1:
                    applyRows({ L"ORDER-A", L"ORDER-C" });
                    break;
                case 2:
                    if (state.presentation.dongles.size() == 2)
                    {
                        state.selectedRow = 1;
                        MoveSelectedRow(0);
                        state.rowAnimations.clear();
                        PendingAction pending;
                        pending.requestId = L"TEST-ROW-ORDER";
                        pending.operation = L"SET_ROW_ORDER";
                        pending.queuedAtMilliseconds = GetTickCount64();
                        pending.eligibleAtMilliseconds =
                            pending.queuedAtMilliseconds;
                        state.pending.actions.push_back(std::move(pending));
                    }
                    break;
                case 3:
                    applyRows({ L"ORDER-A", L"ORDER-B", L"ORDER-C" });
                    break;
                case 4:
                    RemovePending(L"TEST-ROW-ORDER", L"SET_ROW_ORDER");
                    applyRows({ L"ORDER-C", L"ORDER-B", L"ORDER-A" });
                    break;
                case 5:
                    state.pending.actions.erase(
                        std::remove_if(
                            state.pending.actions.begin(),
                            state.pending.actions.end(),
                            [](const PendingAction& action)
                            {
                                return action.requestId == L"TEST-ROW-ORDER";
                            }),
                        state.pending.actions.end());
                    state.authoritative = {};
                    state.stableRowOrder.clear();
                    state.stableRowOrderInitializedFromComplete = false;
                    applyRows({ L"ORDER-A", L"ORDER-C" });
                    break;
                case 6:
                    applyRows({ L"ORDER-A", L"ORDER-B", L"ORDER-C" });
                    break;
                default:
                    break;
                }
                InvalidateRect(window, nullptr, FALSE);
                return 0;
            }
            return 0;
        }
        case TestQueryMessage:
            if (!state.testHooks) return 0;
            if (wParam >= 40 && wParam < 56)
            {
                const int row = static_cast<int>(wParam - 40);
                if (row >= 0 && row < static_cast<int>(state.presentation.dongles.size()))
                {
                    return PackTestPoint(D2D1::Point2F(
                        (state.layout.columns[1] + state.layout.columns[2]) * 0.5f,
                        RowTop(row) + state.layout.rowHeight * 0.5f));
                }
                return 0;
            }
            switch (wParam)
            {
            case 1: return state.selectedRow;
            case 2: return static_cast<LRESULT>(state.presentation.dongles.size());
            case 3:
                if (state.selectedRow >= 0 && state.selectedRow < static_cast<int>(state.presentation.dongles.size()))
                {
                    return static_cast<LRESULT>(state.presentation.dongles[static_cast<std::size_t>(state.selectedRow)].role);
                }
                return -1;
            case 4:
                return PresentedSyncAggregate() == SyncAggregate::Locked
                    ? 1
                    : 0;
            case 7: return state.dragging ? 1 : 0;
            case 8: return state.backendReady ? 1 : 0;
            case 9: return state.backendError ? 1 : 0;
            case 10: return static_cast<LRESULT>(state.authoritative.snapshotGeneration);
            case 11:
                return static_cast<LRESULT>(std::lround(
                    state.layout.rowHeight * 1000.0f));
            case 12: return state.rowAnimations.empty() ? 0 : 1;
            case 13:
                if (state.selectedRow >= 0 && state.selectedRow < static_cast<int>(state.presentation.dongles.size()))
                {
                    return state.presentation.dongles[static_cast<std::size_t>(state.selectedRow)].tracker.empty() ? 1 : 0;
                }
                return 1;
            case 14: return static_cast<LRESULT>(state.hoveredControl.control);
            case 15: return TableScrollbarGeometry().visible ? 1 : 0;
            case 16:
                return static_cast<LRESULT>(std::lround(
                    state.tableScrollOffset * 1000.0f));
            case 18: return state.hoveredRow;
            case 20:
            {
                kotletka::BackendDongle searching;
                searching.serial = L"TEST-CAT";
                searching.role = L"CAT";
                searching.pairingState = L"SEARCHING";
                const Dongle converted = ConvertBackendDongle(searching);
                return converted.pairing && converted.tracker.empty() ? 1 : 0;
            }
            case 21:
            {
                kotletka::BackendDongle linked;
                linked.serial = L"TEST-CAT";
                linked.role = L"CAT";
                linked.trackerLink = L"CONNECTED";
                linked.trackerIdentity = L"PENDING";
                linked.pairingState = L"SEARCHING";
                const Dongle converted = ConvertBackendDongle(linked);
                return converted.pairing && converted.tracker == L"Connecting" ? 1 : 0;
            }
            case 27:
                return static_cast<LRESULT>(state.titleBarRegionUpdateCount);
            case 28:
                return static_cast<LRESULT>(std::lround(
                    (state.layout.height - state.layout.table.bottom) * 1000.0f));
            case 29:
                return ReferenceClientWidthPixels(LogicalMinimumWidth, state.dpi);
            case 33: return PackTestRectangleCenter(state.layout.sync);
            case 35:
            {
                const ScrollbarGeometry scrollbar = TableScrollbarGeometry();
                return scrollbar.visible
                    ? PackTestRectangleCenter(scrollbar.thumb)
                    : 0;
            }
            case 36:
            {
                const ScrollbarGeometry scrollbar = TableScrollbarGeometry();
                if (!scrollbar.visible) return 0;
                return PackTestPoint(D2D1::Point2F(
                    (scrollbar.hitTrack.left + scrollbar.hitTrack.right) * 0.5f,
                    scrollbar.track.bottom - 2.0f));
            }
            case 57:
                return InterlockedCompareExchange(
                        &state.animationFramePending,
                        0,
                        0) != 0
                    || state.animationFallbackTimerRunning
                    ? 1
                    : 0;
            case 60: return state.hoveredCaptionPart;
            case 61: return state.pressedCaptionPart;
            case 62:
            {
                const float top = IsZoomed(state.window)
                    ? 0.0f
                    : state.layout.hairline;
                return PackTestPoint(D2D1::Point2F(
                    state.layout.width - LogicalCaptionButtonWidth * 1.5f,
                    top + LogicalTitleBarHeight * 0.5f));
            }
            case 63: return IsZoomed(state.window) ? 1 : 0;
            case 64: return static_cast<LRESULT>(state.fullFrameDrawCount);
            // 65 was the abandoned dirty-region frame counter. Keep the
            // diagnostic slot stable while returning zero for that retired
            // path; the cache counters remain at their original 66/67 ids.
            case 65: return 0;
            case 66: return static_cast<LRESULT>(state.rowBitmapBuildCount);
            case 67: return static_cast<LRESULT>(state.rowBitmapDrawCount);
            case 68: return static_cast<LRESULT>(state.regionBitmapBuildCount);
            case 69: return static_cast<LRESULT>(state.regionBitmapDrawCount);
            case 70: return static_cast<LRESULT>(state.skippedDragMouseMoveCount);
            case 71: return static_cast<LRESULT>(state.rowBitmapCache.size());
            case 72: return static_cast<LRESULT>(state.textLayoutCache.size());
            case 73:
                return state.motionChromeBitmapCache.bitmap
                    ? static_cast<LRESULT>(
                        state.motionChromeBitmapCache.bitmap->GetPixelSize().width)
                    : 0;
            case 74:
                return state.motionChromeBitmapCache.bitmap
                    ? static_cast<LRESULT>(
                        state.motionChromeBitmapCache.bitmap->GetPixelSize().height)
                    : 0;
            case 75:
                return state.motionChromeBitmapCache.bitmap
                    ? static_cast<LRESULT>(std::lround(
                        state.motionChromeBitmapCache.bitmap->GetSize().width
                            * 1000.0f))
                    : 0;
            case 76:
                return state.motionChromeBitmapCache.bitmap
                    ? static_cast<LRESULT>(std::lround(
                        state.motionChromeBitmapCache.bitmap->GetSize().height
                            * 1000.0f))
                    : 0;
            case 77:
                return static_cast<LRESULT>(std::lround(
                    state.layout.width * 1000.0f));
            case 78:
                return static_cast<LRESULT>(std::lround(
                    state.layout.height * 1000.0f));
            case 79: return PointerCaptureOwned(window) ? 1 : 0;
            case 80: return state.dragCandidate;
            case 81:
            {
                kotletka::BackendDongle failedIdentity;
                failedIdentity.serial = L"TEST-CAT";
                failedIdentity.role = L"CAT";
                failedIdentity.trackerLink = L"CONNECTED";
                failedIdentity.trackerIdentity = L"FAILED";
                failedIdentity.trackerIdentityError = L"synthetic HID timeout";
                const Dongle converted = ConvertBackendDongle(failedIdentity);
                return converted.trackerIdentityFailed
                        && converted.tracker == L"ID not read"
                    ? 1
                    : 0;
            }
            case 82:
                return !SameBackendActionScope(
                        L"1", L"UNPAIR", L"DEVICE-A",
                        L"2", L"UNPAIR", L"DEVICE-B")
                    && SameBackendActionScope(
                        L"1", L"UNPAIR", L"DEVICE-A",
                        L"2", L"UNPAIR", L"DEVICE-A")
                    ? 1
                    : 0;
            case 83:
            {
                Dongle pairing;
                pairing.uid = L"TEST-PAIRING";
                pairing.pairing = true;
                return RowActionCommand(pairing) == L"PAIR"
                        && RowActionBusy(pairing)
                    ? 1
                    : 0;
            }
            case 84:
            {
                kotletka::BackendDongle searching;
                searching.serial = L"TEST-CAT";
                searching.role = L"CAT";
                searching.pairingState = L"SEARCHING";
                searching.pairingRemainingSeconds = 7;
                searching.hasPairingRemainingSeconds = true;
                const Dongle converted = ConvertBackendDongle(searching);
                return converted.pairing
                        && RowActionLabel(converted) == L"Pair"
                    ? 1
                    : 0;
            }
            case 85:
                return static_cast<LRESULT>(std::count_if(
                    state.presentation.dongles.begin(),
                    state.presentation.dongles.end(),
                    [](const Dongle& dongle)
                    {
                        return dongle.motionTargetIntensity
                                > MotionIntensityEpsilon
                            || dongle.motionVisibleIntensity
                                > MotionIntensityEpsilon;
                    }));
            case 86: return state.hasDeferredBackendSnapshot ? 1 : 0;
            case 87: return 0;
            case 88:
                return static_cast<LRESULT>(state.deferredBackendSnapshotCount);
            case 89: return 0;
            case 90: return state.dragPerformanceActive ? 1 : 0;
            case 91:
                if (state.selectedRow >= 0
                    && state.selectedRow < static_cast<int>(state.presentation.dongles.size()))
                {
                    return DongleMotionInterpolationActive(state.presentation.dongles[
                        static_cast<std::size_t>(state.selectedRow)])
                        ? 1
                        : 0;
                }
                return 0;
            case 92:
                if (state.selectedRow >= 0
                    && state.selectedRow < static_cast<int>(state.presentation.dongles.size()))
                {
                    return static_cast<LRESULT>(std::lround(
                        state.presentation.dongles[static_cast<std::size_t>(
                            state.selectedRow)].motionVisibleIntensity
                            * MotionHighlightMaximumOpacity * 1000.0f));
                }
                return 0;
            case 93:
                if (state.selectedRow >= 0
                    && state.selectedRow < static_cast<int>(state.presentation.dongles.size()))
                {
                    return state.presentation.dongles[static_cast<std::size_t>(
                            state.selectedRow)].motionTargetIntensity
                            > MotionIntensityEpsilon
                        ? 1
                        : 0;
                }
                return 0;
            case 94:
                return GetPriorityClass(GetCurrentProcess())
                        == ABOVE_NORMAL_PRIORITY_CLASS
                    ? 1
                    : 0;
            case 95: return state.animationFrameThread != nullptr ? 1 : 0;
            case 96: return state.animationUiPriorityRaised ? 1 : 0;
            case 97:
                return static_cast<LRESULT>(
                    state.dragPerformanceFrameIntervals.size());
            case 98:
            {
                std::vector<double> sorted = state.dragPerformanceFrameIntervals;
                std::sort(sorted.begin(), sorted.end());
                return static_cast<LRESULT>(std::lround(
                    PerformancePercentile(sorted, 0.95) * 1000.0));
            }
            case 99:
                return static_cast<LRESULT>(std::lround(
                    (state.dragPerformanceFrameIntervals.empty()
                        ? 0.0
                        : *std::max_element(
                            state.dragPerformanceFrameIntervals.begin(),
                            state.dragPerformanceFrameIntervals.end()))
                    * 1000.0));
            case 100:
                return state.animationFrameThread != nullptr
                    ? GetThreadPriority(state.animationFrameThread)
                    : THREAD_PRIORITY_ERROR_RETURN;
            case 101:
                if (state.selectedRow >= 0
                    && state.selectedRow < static_cast<int>(state.presentation.dongles.size()))
                {
                    return static_cast<LRESULT>(std::lround(
                        state.presentation.dongles[static_cast<std::size_t>(
                            state.selectedRow)].motionTargetIntensity
                            * MotionHighlightMaximumOpacity * 1000.0f));
                }
                return 0;
            case 105:
                if (state.selectedRow >= 0
                    && state.selectedRow < static_cast<int>(state.presentation.dongles.size()))
                {
                    const double rowAnimationNow = AdvanceRowAnimationClock(
                        AnimationTimeSeconds());
                    return static_cast<LRESULT>(std::lround(
                        RowAnimationOffset(
                            state.presentation.dongles[static_cast<std::size_t>(
                                state.selectedRow)],
                            rowAnimationNow)
                        * 1000.0f));
                }
                return 0;
            case 110:
                return state.animationMmcssHandle != nullptr ? 1 : 0;
            case 111:
                return state.animationMmcssPriorityRaised ? 1 : 0;
            case 112:
                return static_cast<LRESULT>(state.animationMmcssLastError);
            case 113:
                return static_cast<LRESULT>(InterlockedCompareExchange(
                    &state.animationClockMmcssActive, 0, 0));
            case 114:
                return static_cast<LRESULT>(InterlockedCompareExchange(
                    &state.animationClockMmcssPriorityRaised, 0, 0));
            case 115:
                return static_cast<LRESULT>(InterlockedCompareExchange(
                    &state.animationClockMmcssLastError, 0, 0));
            case 116:
            {
                const std::vector<double> sorted = SortedPerformanceSamples(
                    state.dragClockScheduleMilliseconds);
                return static_cast<LRESULT>(std::lround(
                    PerformancePercentile(sorted, 0.95) * 1000.0));
            }
            case 117:
            {
                const std::vector<double> sorted = SortedPerformanceSamples(
                    state.dragClockWaitMilliseconds);
                return static_cast<LRESULT>(std::lround(
                    PerformancePercentile(sorted, 0.95) * 1000.0));
            }
            case 118:
            {
                const std::vector<double> sorted = SortedPerformanceSamples(
                    state.dragDispatchMilliseconds);
                return static_cast<LRESULT>(std::lround(
                    PerformancePercentile(sorted, 0.95) * 1000.0));
            }
            case 119:
            {
                const std::vector<double> sorted = SortedPerformanceSamples(
                    state.dragRenderCpuMilliseconds);
                return static_cast<LRESULT>(std::lround(
                    PerformancePercentile(sorted, 0.95) * 1000.0));
            }
            case 120:
            {
                const std::vector<double> sorted = SortedPerformanceSamples(
                    state.dragEndDrawMilliseconds);
                return static_cast<LRESULT>(std::lround(
                    PerformancePercentile(sorted, 0.95) * 1000.0));
            }
            case 121:
            {
                const std::vector<double> sorted = SortedPerformanceSamples(
                    state.dragPointerMessageIntervals);
                return static_cast<LRESULT>(std::lround(
                    PerformancePercentile(sorted, 0.95) * 1000.0));
            }
            case 122:
            {
                const std::vector<double> sorted = SortedPerformanceSamples(
                    state.dragPointerAgeMilliseconds);
                return static_cast<LRESULT>(std::lround(
                    PerformancePercentile(sorted, 0.95) * 1000.0));
            }
            case 123:
            {
                std::vector<double> sorted = state.dragPerformanceFrameIntervals;
                std::sort(sorted.begin(), sorted.end());
                return static_cast<LRESULT>(std::lround(
                    PerformancePercentile(sorted, 0.95) * 1000.0));
            }
            case 124:
                return static_cast<LRESULT>(std::lround(
                    (state.dragPerformanceFrameIntervals.empty()
                        ? 0.0
                        : *std::max_element(
                            state.dragPerformanceFrameIntervals.begin(),
                            state.dragPerformanceFrameIntervals.end()))
                    * 1000.0));
            case 125:
                return static_cast<LRESULT>(std::lround(
                    MaximumPerformanceSample(
                        state.dragClockScheduleMilliseconds) * 1000.0));
            case 126:
                return static_cast<LRESULT>(std::lround(
                    MaximumPerformanceSample(
                        state.dragClockWaitMilliseconds) * 1000.0));
            case 127:
                return static_cast<LRESULT>(std::lround(
                    MaximumPerformanceSample(
                        state.dragDispatchMilliseconds) * 1000.0));
            case 128:
                return static_cast<LRESULT>(std::lround(
                    MaximumPerformanceSample(
                        state.dragRenderCpuMilliseconds) * 1000.0));
            case 129:
                return static_cast<LRESULT>(std::lround(
                    MaximumPerformanceSample(
                        state.dragEndDrawMilliseconds) * 1000.0));
            case 130:
                return static_cast<LRESULT>(std::lround(
                    MaximumPerformanceSample(
                        state.dragPointerMessageIntervals) * 1000.0));
            case 131:
                return static_cast<LRESULT>(std::lround(
                    MaximumPerformanceSample(
                        state.dragPointerAgeMilliseconds) * 1000.0));
            case 140: return state.dragOverlayRequested ? 1 : 0;
            case 141: return state.dragOverlayActive ? 1 : 0;
            case 142: return state.dragOverlayVisible ? 1 : 0;
            case 143: return state.dragOverlaySuppressed ? 1 : 0;
            case 144:
                return static_cast<LRESULT>(
                    static_cast<long long>(state.dragOverlayLastHresult));
            case 145: return SyncButtonPrimary() ? 1 : 0;
            case 146: return state.spinnerTimerRunning ? 1 : 0;
            case 147:
                return static_cast<LRESULT>(
                    SpinnerHeadIndex(AnimationTimeSeconds()));
            case 148:
            {
                for (int row = 0;
                    row < static_cast<int>(state.presentation.dongles.size());
                    ++row)
                {
                    const Dongle& dongle = state.presentation.dongles[
                        static_cast<std::size_t>(row)];
                    if (dongle.pairing)
                    {
                        return RowActionBusy(dongle)
                                && ActionBlocked({ Control::RowAction, row })
                            ? 1
                            : 0;
                    }
                }
                return 0;
            }
            case 149:
                for (const Dongle& dongle : state.presentation.dongles)
                {
                    if (dongle.pairing)
                    {
                        return RowActionLabel(dongle) == L"Pair"
                            ? 1
                            : 0;
                    }
                }
                return 0;
            case 150:
                for (const Dongle& dongle : state.presentation.dongles)
                {
                    if (dongle.pairing)
                    {
                        return dongle.tracker.empty() ? 1 : 0;
                    }
                }
                return 0;
            case 151:
                for (int row = 0;
                    row < static_cast<int>(state.presentation.dongles.size());
                    ++row)
                {
                    if (state.presentation.dongles[static_cast<std::size_t>(row)].pairing)
                    {
                        return PackTestRectangleCenter(RowActionRectangle(row));
                    }
                }
                return 0;
            case 152:
                return ActionBlocked({ Control::Sync }) ? 1 : 0;
            case 153:
                return static_cast<LRESULT>(std::count_if(
                    state.pending.actions.begin(),
                    state.pending.actions.end(),
                    [](const PendingAction& action)
                    {
                        return action.requestId == L"TEST-SYNC-PENDING";
                    }));
            case 154: return PairAllBusy() ? 1 : 0;
            case 155:
                return ActionBlocked({ Control::BindAll }) ? 1 : 0;
            case 156:
                return ButtonBusyAnimationsActive() ? 1 : 0;
            case 157:
            {
                float maximum = 0.0f;
                for (const auto& item : state.buttonBusyAnimations)
                {
                    maximum = std::max(maximum, item.second.value);
                }
                return static_cast<LRESULT>(
                    std::lround(maximum * 1000.0f));
            }
            case 158: return state.backendError ? 1 : 0;
            case 159:
                return state.backendError
                    ? PackTestRectangleCenter(BackendNoticeDismissRectangle())
                    : 0;
            case 160:
                return static_cast<LRESULT>(std::lround(
                    Height(BackendNoticeRectangle()) * 1000.0f));
            case 161:
            {
                const D2D1_RECT_F notice = BackendNoticeRectangle();
                const D2D1_RECT_F text = BackendNoticeTextRectangle();
                return text.left >= notice.left
                        && text.top >= notice.top
                        && text.right <= notice.right
                        && text.bottom <= notice.bottom
                    ? 1
                    : 0;
            }
            case 162: return 0;
            case 163: return LiveValueAnimationsActive() ? 1 : 0;
            case 164:
                if (state.selectedRow >= 0
                    && state.selectedRow < static_cast<int>(state.presentation.dongles.size()))
                {
                    return static_cast<LRESULT>(std::count_if(
                        state.presentation.dongles[static_cast<std::size_t>(
                            state.selectedRow)].channels.begin(),
                        state.presentation.dongles[static_cast<std::size_t>(
                            state.selectedRow)].channels.end(),
                        [](const Channel& channel)
                        {
                            return ChannelValueAnimationActive(channel);
                        }));
                }
                return 0;
            case 165:
                if (state.selectedRow >= 0
                    && state.selectedRow < static_cast<int>(state.presentation.dongles.size()))
                {
                    return RowActionBusy(state.presentation.dongles[
                        static_cast<std::size_t>(state.selectedRow)])
                        ? 1
                        : 0;
                }
                return 0;
            case 166:
                if (state.selectedRow >= 0
                    && state.selectedRow < static_cast<int>(state.presentation.dongles.size()))
                {
                    return state.presentation.dongles[static_cast<std::size_t>(
                        state.selectedRow)].tracker.empty()
                        ? 1
                        : 0;
                }
                return 1;
            case 167:
                if (state.selectedRow >= 0
                    && state.selectedRow < static_cast<int>(state.presentation.dongles.size()))
                {
                    return static_cast<LRESULT>(std::count_if(
                        state.presentation.dongles[static_cast<std::size_t>(
                            state.selectedRow)].channels.begin(),
                        state.presentation.dongles[static_cast<std::size_t>(
                            state.selectedRow)].channels.end(),
                        [](const Channel& channel)
                        {
                            return channel.hasRssi;
                        }));
                }
                return 0;
            case 168:
                return PackTestPoint(D2D1::Point2F(
                    state.layout.table.left,
                    state.layout.table.bottom));
            case 169:
                return static_cast<LRESULT>(std::lround(
                    state.tableCornerMaskInset * 1000.0f));
            case 170:
            {
                const float top = IsZoomed(state.window)
                    ? 0.0f
                    : state.layout.hairline;
                return CaptionPartAtPoint(D2D1::Point2F(
                    state.layout.width - LogicalCaptionButtonWidth * 1.5f,
                    top + LogicalTitleBarHeight * 0.5f));
            }
            case 171:
                return PackTestPoint(D2D1::Point2F(
                    state.layout.table.right,
                    state.layout.table.bottom));
            case 173:
                return static_cast<LRESULT>(std::lround(
                    PanelCornerRadius() * 1000.0f));
            case 174:
            case 175:
            case 176:
            {
                if (state.selectedRow < 0
                    || state.selectedRow >= static_cast<int>(
                        state.presentation.dongles.size()))
                {
                    return 0;
                }
                const auto found = state.buttonBusyAnimations.find(
                    ButtonBusyAnimationKey(
                        Control::RowAction,
                        state.selectedRow));
                if (found == state.buttonBusyAnimations.end()) return 0;
                const ButtonBusyAnimation& animation = found->second;
                if (wParam == 174) return animation.semanticHeld ? 1 : 0;
                if (wParam == 175)
                {
                    if (animation.heldText == L"Pair") return 1;
                    if (animation.heldText == L"Unpair") return 2;
                    return 0;
                }
                return animation.heldPrimary ? 1 : 0;
            }
            case 177:
                if (state.selectedRow >= 0
                    && state.selectedRow < static_cast<int>(
                        state.presentation.dongles.size()))
                {
                    Dongle visualStorage;
                    return PresentedDongle(
                        state.presentation.dongles[static_cast<std::size_t>(
                            state.selectedRow)],
                        visualStorage).tracker.empty()
                        ? 1
                        : 0;
                }
                return 1;
            case 178:
                if (state.selectedRow >= 0
                    && state.selectedRow < static_cast<int>(
                        state.presentation.dongles.size()))
                {
                    return static_cast<LRESULT>(std::count_if(
                        state.presentation.dongles[static_cast<std::size_t>(
                            state.selectedRow)].channels.begin(),
                        state.presentation.dongles[static_cast<std::size_t>(
                            state.selectedRow)].channels.end(),
                        [](const Channel& channel)
                        {
                            return ChannelValueAnimationActive(channel);
                        }));
                }
                return 0;
            case 179:
                if (state.selectedRow >= 0
                    && state.selectedRow < static_cast<int>(
                        state.presentation.dongles.size()))
                {
                    return state.presentation.dongles[static_cast<std::size_t>(
                        state.selectedRow)].tracker == L"LHR-1234ABCD"
                        ? 1
                        : 0;
                }
                return 0;
            case 180: return state.trackerRetargetClockChanged ? 1 : 0;
            case 181:
            case 182:
            {
                const auto found = state.buttonBusyAnimations.find(
                    ButtonBusyAnimationKey(Control::Sync, -1));
                if (found == state.buttonBusyAnimations.end()) return 0;
                const ButtonBusyAnimation& animation = found->second;
                if (wParam == 182) return animation.heldPrimary ? 1 : 0;
                if (animation.heldText == L"Enable SYNC") return 1;
                if (animation.heldText == L"Disable SYNC") return 2;
                return 0;
            }
            case 183:
                return static_cast<LRESULT>(PresentedSyncAggregate());
            case 184:
            case 185:
            {
                if (state.selectedRow < 0
                    || state.selectedRow >= static_cast<int>(
                        state.presentation.dongles.size()))
                {
                    return 0;
                }
                const Dongle& live = state.presentation.dongles[
                    static_cast<std::size_t>(state.selectedRow)];
                Dongle visualStorage;
                const Dongle& visual = PresentedDongle(live, visualStorage);
                if (wParam == 184)
                {
                    return static_cast<LRESULT>(live.role);
                }
                if (wParam == 185)
                {
                    return static_cast<LRESULT>(visual.role);
                }
                return static_cast<LRESULT>(visual.role);
            }
            case 188:
            {
                const std::wstring label = SyncButtonLabel();
                if (label == L"Enable SYNC") return 1;
                if (label == L"Disable SYNC") return 2;
                return 0;
            }
            case 189:
                return static_cast<LRESULT>(
                    state.authoritative.snapshotGeneration);
            case 190:
            {
                if (state.presentation.dongles.empty()) return -1;
                const std::wstring& tracker =
                    state.presentation.dongles.front().tracker;
                if (tracker.empty()) return 0;
                if (tracker == L"Connecting") return 1;
                if (tracker == L"ID not read") return 3;
                return 2;
            }
            case 191:
                return static_cast<LRESULT>(
                    state.authoritative.syncAggregate);
            case 192:
            {
                if (state.presentation.dongles.empty()) return -1;
                Dongle storage;
                const Dongle& visual = PresentedDongle(
                    state.presentation.dongles.front(),
                    storage);
                if (visual.tracker.empty()) return 0;
                if (visual.tracker == L"Connecting") return 1;
                if (visual.tracker == L"ID not read") return 3;
                return 2;
            }
            case 193:
                return static_cast<LRESULT>(
                    state.pending.pairingAwaitingSnapshot.size());
            case 194:
                return static_cast<LRESULT>(state.pending.actions.size());
            case 195: return state.startupCloakSucceeded ? 1 : 0;
            case 196: return state.startupFirstFramePrepared ? 1 : 0;
            case 197: return state.startupUncloakSucceeded ? 1 : 0;
            case 198:
            case 199:
            {
                const auto encode = [](const std::vector<std::wstring>& keys)
                {
                    LRESULT result = 0;
                    for (const std::wstring& key : keys)
                    {
                        if (key == L"ORDER-A") result = result * 10 + 1;
                        else if (key == L"ORDER-B") result = result * 10 + 2;
                        else if (key == L"ORDER-C") result = result * 10 + 3;
                    }
                    return result;
                };
                return wParam == 198
                    ? encode(VisibleRowOrder())
                    : encode(state.stableRowOrder);
            }
            case 200: return DarkThemeEnabled() ? 1 : 0;
            case 201:
            {
                const float top = IsZoomed(state.window)
                    ? 0.0f
                    : state.layout.hairline;
                const float minimizeLeft = state.layout.width
                    - LogicalCaptionButtonWidth * 3.0f;
                const float themeLeft = minimizeLeft - LogicalThemeButtonWidth;
                return PackTestPoint(D2D1::Point2F(
                    (themeLeft + minimizeLeft) * 0.5f,
                    top + LogicalTitleBarHeight * 0.5f));
            }
            case 202:
            {
                const float top = IsZoomed(state.window)
                    ? 0.0f
                    : state.layout.hairline;
                const float minimizeLeft = state.layout.width
                    - LogicalCaptionButtonWidth * 3.0f;
                const float themeLeft = minimizeLeft - LogicalThemeButtonWidth;
                return CaptionPartAtPoint(D2D1::Point2F(
                    (themeLeft + minimizeLeft) * 0.5f,
                    top + LogicalTitleBarHeight * 0.5f));
            }
            case 203: return static_cast<LRESULT>(static_cast<std::uint32_t>(Canvas));
            case 204: return static_cast<LRESULT>(static_cast<std::uint32_t>(Surface));
            case 205: return static_cast<LRESULT>(static_cast<std::uint32_t>(Ink));
            case 206:
                return static_cast<LRESULT>(std::lround(
                    state.themeAnimation.value * 1000.0f));
            case 207: return ThemeAnimationActive() ? 1 : 0;
            case 208: return static_cast<LRESULT>(static_cast<std::uint32_t>(Blue));
            case 209: return static_cast<LRESULT>(static_cast<std::uint32_t>(ButtonText));
            case 210: return static_cast<LRESULT>(static_cast<std::uint32_t>(ButtonOutline));
            case 215: return PackTestRectangleCenter(state.layout.hopPlan);
            case 216: return HopPlanButtonPrimary() ? 1 : 0;
            case 217: return HopPlanPending() ? 1 : 0;
            case 218: return ActionBlocked({ Control::HopPlan }) ? 1 : 0;
            case 219:
                // Toolbar order: Optimize, Reset, statistics, pairing group.
                return (state.layout.reset.left > state.layout.optimize.right
                    && state.layout.stats.left > state.layout.reset.right
                    && state.layout.bindAll.left > state.layout.stats.right)
                    ? static_cast<LRESULT>(std::lround(
                        Width(state.layout.stats)))
                    : 0;
            case 228: return PackTestRectangleCenter(state.layout.optimize);
            case 229: return PackTestRectangleCenter(state.layout.reset);
            case 230: return state.radioDialog.open ? 1 : 0;
            case 231: return RadioSelectionCount();
            case 232: return PackTestRectangleCenter(RadioDialogBounds().all);
            case 233: return PackTestRectangleCenter(RadioDialogRow(0));
            case 234: return PackTestRectangleCenter(RadioDialogBounds().submit);
            case 235: return PackTestRectangleCenter(state.radioDialog.done
                ? RadioDialogBounds().submit : RadioDialogBounds().cancel);
            case 236: return state.radioDialog.done ? 1 : 0;
            case 237: return state.radioDialog.busy ? 1 : 0;
            case 238: return static_cast<LRESULT>(state.radioDialog.entries.size());
            case 239: return state.radioDialog.reset ? 1 : 0;
            case 240: return state.pressedControl.control != Control::None
                && state.pressedInside ? 1 : 0;
            case 221:
            {
                // lParam selects the row, so the hop model of every CAT can
                // be checked without disturbing the selection. The table no
                // longer colours the hop anchor; only the model is reported.
                if (lParam < 0
                    || lParam >= static_cast<LPARAM>(
                        state.presentation.dongles.size()))
                {
                    return 0;
                }
                const Dongle& selected = state.presentation.dongles[
                    static_cast<std::size_t>(lParam)];
                if (selected.role != Role::Cat) return 0;
                // Reported model values, each offset by one so that
                // "not reported" is distinguishable from anchor zero.
                return (selected.hopAnchor + 1)
                    | ((selected.hopPlanAnchor + 1) << 4)
                    | ((selected.hopCorrections + 1) << 8)
                    | ((selected.hopRecommended + 1) << 16);
            }
            case 222:
                return (state.testHopPlanPrompt.empty() ? 0 : 1)
                    | (state.testHopPlanPrompt.find(
                        L"reboots for about 2 s")
                        != std::wstring::npos ? 2 : 0)
                    | (state.testHopPlanConfirm ? 4 : 0)
                    | (state.testHopPlanPrompt.find(L"no hop plan support")
                        != std::wstring::npos ? 8 : 0)
                    | (state.testHopPlanWrites << 8);
            case 223:
            {
                int flagged{};
                for (const Dongle& dongle : state.presentation.dongles)
                {
                    if (dongle.role == Role::Cat
                        && dongle.hopSupport == L"UNSUPPORTED")
                    {
                        ++flagged;
                    }
                }
                return flagged;
            }
            case 224:
                return static_cast<LRESULT>(std::lround(
                    Height(TableBodyViewport()) * state.dpi / 96.0f));
            case 225:
            {
                MINMAXINFO limits{};
                SendMessageW(window, WM_GETMINMAXINFO, 0,
                    reinterpret_cast<LPARAM>(&limits));
                return limits.ptMinTrackSize.y;
            }
            case 226:
            {
                const auto scrollbar = TableScrollbarGeometry();
                return scrollbar.visible ? PackTestPoint(D2D1::Point2F(
                    state.layout.table.right + 4.0f,
                    (scrollbar.thumb.top + scrollbar.thumb.bottom) * 0.5f)) : 0;
            }
            case 227: return state.scrollbarDragging ? 1 : 0;
            case 241: return state.windowHeightFollowsRows ? 1 : 0;
            case 211: return static_cast<LRESULT>(static_cast<std::uint32_t>(Line));
            case 212: return static_cast<LRESULT>(static_cast<std::uint32_t>(LineStrong));
            case 213:
            case 214:
            {
                const float top = IsZoomed(state.window)
                    ? 0.0f
                    : state.layout.hairline;
                const float minimizeLeft = state.layout.width
                    - LogicalCaptionButtonWidth * 3.0f;
                const float themeLeft = minimizeLeft - LogicalThemeButtonWidth;
                const D2D1_POINT_2F outsideCircle = D2D1::Point2F(
                    themeLeft + 1.0f,
                    top + LogicalTitleBarHeight * 0.5f);
                return wParam == 213
                    ? PackTestPoint(outsideCircle)
                    : CaptionPartAtPoint(outsideCircle);
            }
            default: return 0;
            }
#endif
        case kotletka::BackendSnapshotMessage:
        {
            kotletka::BackendSnapshot snapshot;
            if (state.backend.TakeSnapshot(snapshot))
            {
                if (!BackendPayloadAllowed(L"SNAPSHOT")) return 0;
                const bool complete = snapshot.complete;
                const std::uint64_t newestGeneration = std::max(
                    state.authoritative.snapshotGeneration,
                    state.hasDeferredBackendSnapshot
                        ? state.deferredBackendSnapshot.generation
                        : std::uint64_t{});
                if (snapshot.generation <= newestGeneration)
                {
                    Audit(
                        L"backend.snapshot.discarded",
                        {
                            { L"generation", std::to_wstring(
                                snapshot.generation) },
                            { L"accepted_generation", std::to_wstring(
                                newestGeneration) },
                            { L"reason", L"stale_or_duplicate_before_queue" },
                        });
                    return 0;
                }
                bool applied = false;
                if (RowVisualMotionActive())
                {
                    state.deferredBackendSnapshot = std::move(snapshot);
                    state.hasDeferredBackendSnapshot = true;
                    ++state.deferredBackendSnapshotCount;
                }
                else
                {
                    ApplyBackendSnapshot(snapshot);
                    applied = true;
                }
                if (applied)
                {
                    InvalidateRect(window, nullptr, FALSE);
                    if (complete)
                    {
                        RevealStartupWindow(L"complete_snapshot");
                    }
                }
            }
            return 0;
        }
        case kotletka::BackendEventMessage:
            DrainBackendEvents();
            if (state.backendError)
            {
                RevealStartupWindow(L"backend_error");
            }
            InvalidateRect(window, nullptr, FALSE);
            return 0;
        case kotletka::BackendMotionMessage:
        {
            kotletka::BackendMotionBatch batch;
            if (state.backend.TakeMotion(batch))
            {
                if (!BackendPayloadAllowed(L"MOTION")) return 0;
                // Motion changes only one or a few scalar targets and never
                // mutates row geometry, so it remains safe during a drag.
                ApplyBackendMotion(batch);
            }
            return 0;
        }
        case kotletka::BackendPlanMessage:
        {
            kotletka::BackendOptimizationPlan plan;
            if (state.backend.TakePlan(plan))
            {
                if (!BackendPayloadAllowed(L"PLAN")) return 0;
                ConfirmOptimizationPlan(plan);
                InvalidateRect(window, nullptr, FALSE);
            }
            return 0;
        }
        case kotletka::BackendHopPlanMessage:
        {
            kotletka::BackendHopPlan plan;
            if (state.backend.TakeHopPlan(plan))
            {
                if (!BackendPayloadAllowed(L"HOP_PLAN")) return 0;
                ConfirmHopPlan(plan);
                InvalidateRect(window, nullptr, FALSE);
            }
            return 0;
        }
        case WM_CLOSE:
            if (state.radioDialog.busy) return 0;
            return DefWindowProcW(window, message, wParam, lParam);
        case WM_DESTROY:
            Audit(L"application.window_destroyed");
            FlushThemePreference();
            HideDragOverlay();
            ReleaseDragOverlayResources();
            InterlockedExchange(&state.animationFrameStopping, 1);
            KillTimer(window, AnimationTimerId);
            KillTimer(window, SpinnerTimerId);
            KillTimer(window, StartupRevealTimerId);
            state.animationFallbackTimerRunning = false;
            state.spinnerTimerRunning = false;
            state.startupRevealPending = false;
            if (state.animationFrameEvent != nullptr)
            {
                SetEvent(state.animationFrameEvent);
            }
            if (state.animationFrameThread != nullptr)
            {
                WaitForSingleObject(state.animationFrameThread, 3000);
                CloseHandle(state.animationFrameThread);
                state.animationFrameThread = nullptr;
            }
            if (state.animationFrameEvent != nullptr)
            {
                CloseHandle(state.animationFrameEvent);
                state.animationFrameEvent = nullptr;
            }
            InterlockedExchange(&state.animationFramePending, 0);
            RestoreAnimationUiPriority();
            state.rowAnimations.clear();
            state.backend.Stop();
            Audit(L"backend.stopped");
            DiscardDeviceResources();
            PostQuitMessage(0);
            return 0;
        default:
            return DefWindowProcW(window, message, wParam, lParam);
        }
    }

    RECT InitialWindowRectangle(UINT dpi)
    {
        POINT origin{};
        HMONITOR monitor = MonitorFromPoint(origin, MONITOR_DEFAULTTOPRIMARY);
        MONITORINFO monitorInformation{ sizeof(monitorInformation) };
        GetMonitorInfoW(monitor, &monitorInformation);
        const int width = ReferenceClientWidthPixels(LogicalInitialWidth, dpi);
        const int height = WindowHeightForRows(InitialVisibleRows, dpi);
        const RECT work = monitorInformation.rcWork;
        const LONG left = work.left + std::max<LONG>(0, (work.right - work.left - width) / 2);
        const LONG top = work.top + std::max<LONG>(0, (work.bottom - work.top - height) / 2);
        return RECT{ left, top, left + width, top + height };
    }

    std::wstring ParentDirectory(const std::wstring& path)
    {
        const std::size_t separator = path.find_last_of(L"\\/");
        return separator == std::wstring::npos ? L"" : path.substr(0, separator);
    }

    std::wstring ApplicationDirectory()
    {
        std::vector<wchar_t> configured(32768, L'\0');
        const DWORD configuredLength = GetEnvironmentVariableW(
            RuntimeDirectoryEnvironment,
            configured.data(),
            static_cast<DWORD>(configured.size()));
        if (configuredLength > 0
            && static_cast<std::size_t>(configuredLength) < configured.size())
        {
            return std::wstring(
                configured.data(), static_cast<std::size_t>(configuredLength));
        }
        std::vector<wchar_t> buffer(32768, L'\0');
        const DWORD length = GetModuleFileNameW(
            nullptr,
            buffer.data(),
            static_cast<DWORD>(buffer.size()));
        if (length == 0 || static_cast<std::size_t>(length) >= buffer.size()) return L"";
        const std::wstring module(buffer.data(), static_cast<std::size_t>(length));
        return ParentDirectory(module);
    }

    std::wstring DevelopmentWorkspaceDirectory()
    {
        return ParentDirectory(ParentDirectory(ApplicationDirectory()));
    }

    struct ScopedKernelHandle
    {
        HANDLE value{};

        ~ScopedKernelHandle()
        {
            if (value != nullptr) CloseHandle(value);
        }

        ScopedKernelHandle() = default;
        ScopedKernelHandle(const ScopedKernelHandle&) = delete;
        ScopedKernelHandle& operator=(const ScopedKernelHandle&) = delete;
    };

    void ActivateExistingCoordinatorWindow() noexcept
    {
        HWND existing = FindWindowW(WindowClassName, nullptr);
        if (existing == nullptr) return;
        if (IsIconic(existing)) ShowWindowAsync(existing, SW_RESTORE);
        ShowWindowAsync(existing, SW_SHOW);
        if (!SetForegroundWindow(existing))
        {
            FLASHWINFO flash{
                sizeof(flash),
                existing,
                FLASHW_TRAY | FLASHW_TIMERNOFG,
                2,
                0
            };
            FlashWindowEx(&flash);
        }
    }

    std::vector<std::wstring> ProcessArguments()
    {
        int count{};
        LPWSTR* values = CommandLineToArgvW(GetCommandLineW(), &count);
        if (values == nullptr || count <= 1)
        {
            if (values != nullptr) LocalFree(values);
            return {};
        }
        std::vector<std::wstring> result;
        result.reserve(static_cast<std::size_t>(count - 1));
        for (int index = 1; index < count; ++index)
        {
            result.emplace_back(values[index]);
        }
        LocalFree(values);
        return result;
    }

    bool HasProcessArgument(
        const std::vector<std::wstring>& arguments,
        const wchar_t* expected)
    {
        return std::find(arguments.begin(), arguments.end(), expected)
            != arguments.end();
    }
}

int WINAPI KotletkaCoordinatorRun(
    HINSTANCE instance,
    PWSTR commandLine,
    int showCommand)
{
    SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
    const bool processPriorityRaised = SetPriorityClass(
        GetCurrentProcess(),
        ABOVE_NORMAL_PRIORITY_CLASS) != FALSE;
    const HRESULT apartmentResult = CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);
    if (FAILED(apartmentResult) && apartmentResult != RPC_E_CHANGED_MODE)
    {
        return static_cast<int>(apartmentResult);
    }

    state.instance = instance;
    const std::vector<std::wstring> arguments = ProcessArguments();
#if defined(KOTLETKA_ENABLE_TEST_HOOKS)
    state.previewMode = HasProcessArgument(arguments, L"--preview");
    state.testHooks = state.previewMode
        || HasProcessArgument(arguments, L"--test-hooks");
    state.allowDevelopmentBackend = HasProcessArgument(
        arguments,
        L"--dev-backend");
#endif
    state.diagnosticsEnabled = HasProcessArgument(arguments, L"--diagnostics");
    state.dragOverlayRequested = !HasProcessArgument(
        arguments,
        L"--no-drag-overlay");
    if (HasProcessArgument(arguments, L"--dark-theme"))
    {
        currentTheme = Theme::Dark;
    }
    else if (HasProcessArgument(arguments, L"--light-theme") || PreviewMode())
    {
        currentTheme = Theme::Light;
    }
    else
    {
        currentTheme = LoadPreferredTheme();
    }
    state.themeAnimation.value = DarkThemeEnabled() ? 1.0f : 0.0f;
    state.themeAnimation.from = state.themeAnimation.value;
    state.themeAnimation.target = state.themeAnimation.value;
    state.themeAnimation.animating = false;
    ScopedKernelHandle singleInstance;
    if (!PreviewMode())
    {
        SetLastError(ERROR_SUCCESS);
        singleInstance.value = CreateMutexW(
            nullptr,
            FALSE,
            SingleInstanceMutexName);
        if (singleInstance.value == nullptr)
        {
            const DWORD mutexError = GetLastError();
            CoUninitialize();
            return static_cast<int>(mutexError);
        }
        if (GetLastError() == ERROR_ALREADY_EXISTS)
        {
            ActivateExistingCoordinatorWindow();
            CoUninitialize();
            return 0;
        }
    }
    if (state.diagnosticsEnabled)
    {
        state.audit.Start(KOTLETKA_COORDINATOR_VERSION_WSTRING);
        Audit(
            L"application.start",
            { { L"command_line", commandLine == nullptr ? L"" : commandLine } });
    }
    state.presentation.dongles = PreviewMode()
        ? CreatePreviewDongles()
        : std::vector<Dongle>{};
    RebuildDongleIndex();
    if (!state.presentation.dongles.empty())
    {
        state.selectedRow = std::clamp(state.selectedRow, 0, static_cast<int>(state.presentation.dongles.size()) - 1);
    }
    HRESULT hr = CreateDeviceIndependentResources();
    if (FAILED(hr))
    {
        Audit(
            L"application.resource_initialization_failed",
            { { L"hresult", std::to_wstring(static_cast<long long>(hr)) } });
        CoUninitialize();
        return static_cast<int>(hr);
    }

    WNDCLASSEXW windowClass{ sizeof(windowClass) };
    windowClass.style = CS_DBLCLKS;
    windowClass.lpfnWndProc = WindowProcedure;
    windowClass.hInstance = instance;
    windowClass.hIcon = reinterpret_cast<HICON>(LoadImageW(
        instance, MAKEINTRESOURCEW(ApplicationIconResource), IMAGE_ICON,
        GetSystemMetrics(SM_CXICON), GetSystemMetrics(SM_CYICON), LR_DEFAULTCOLOR));
    windowClass.hIconSm = reinterpret_cast<HICON>(LoadImageW(
        instance, MAKEINTRESOURCEW(ApplicationIconResource), IMAGE_ICON,
        GetSystemMetrics(SM_CXSMICON), GetSystemMetrics(SM_CYSMICON), LR_DEFAULTCOLOR));
    windowClass.hCursor = LoadCursorW(nullptr, IDC_ARROW);
    windowClass.hbrBackground = nullptr;
    windowClass.lpszClassName = WindowClassName;
    if (!RegisterClassExW(&windowClass))
    {
        const DWORD registrationError = GetLastError();
        Audit(
            L"application.window_class_failed",
            { { L"win32_error", std::to_wstring(registrationError) } });
        CoUninitialize();
        return static_cast<int>(registrationError);
    }

    bool dragOverlayClassRegistered = false;
    if (state.dragOverlayRequested)
    {
        WNDCLASSEXW overlayClass{ sizeof(overlayClass) };
        overlayClass.lpfnWndProc = DragOverlayWindowProcedure;
        overlayClass.hInstance = instance;
        overlayClass.hCursor = LoadCursorW(nullptr, IDC_ARROW);
        overlayClass.hbrBackground = nullptr;
        overlayClass.lpszClassName = DragOverlayWindowClassName;
        dragOverlayClassRegistered = RegisterClassExW(&overlayClass) != FALSE;
        if (!dragOverlayClassRegistered)
        {
            state.dragOverlaySuppressed = true;
            state.dragOverlayLastHresult = HRESULT_FROM_WIN32(GetLastError());
        }
    }

    state.dpi = GetDpiForSystem();
    const RECT initial = InitialWindowRectangle(state.dpi);
    state.window = CreateWindowExW(
        0,
        WindowClassName,
        WindowTitle,
        NativeWindowStyle
            | (state.dragOverlayRequested ? WS_CLIPCHILDREN : 0),
        initial.left,
        initial.top,
        initial.right - initial.left,
        initial.bottom - initial.top,
        nullptr,
        nullptr,
        instance,
        nullptr);
    if (!state.window)
    {
        const DWORD creationError = GetLastError();
        Audit(
            L"application.window_creation_failed",
            { { L"win32_error", std::to_wstring(creationError) } });
        if (dragOverlayClassRegistered)
        {
            UnregisterClassW(DragOverlayWindowClassName, instance);
        }
        UnregisterClassW(WindowClassName, instance);
        CoUninitialize();
        return static_cast<int>(creationError);
    }

    if (state.dragOverlayRequested && dragOverlayClassRegistered)
    {
        state.dragOverlayWindow = CreateWindowExW(
            WS_EX_NOACTIVATE
                | WS_EX_TRANSPARENT
                | WS_EX_NOPARENTNOTIFY
                | WS_EX_NOREDIRECTIONBITMAP,
            DragOverlayWindowClassName,
            L"",
            WS_CHILD | WS_CLIPSIBLINGS,
            0,
            0,
            1,
            1,
            state.window,
            nullptr,
            instance,
            nullptr);
        if (!state.dragOverlayWindow)
        {
            state.dragOverlaySuppressed = true;
            state.dragOverlayLastHresult = HRESULT_FROM_WIN32(GetLastError());
        }
    }

    state.dpi = std::max<UINT>(96, GetDpiForWindow(state.window));
    ApplyDwmThemeAttribute();
    RefreshTopBorderColors();
    HRESULT titleBarResult = ConfigureNativeTitleBar(
        state.window,
        &state.titleBarHeight,
        &state.titleBarLeftInset,
        &state.titleBarRightInset);
    if (SUCCEEDED(titleBarResult))
    {
        titleBarResult = RemoveStockCaptionStyle(state.window);
    }
    state.customTitleBar = SUCCEEDED(titleBarResult);
    if (!state.customTitleBar)
    {
        Audit(
            L"application.titlebar_failed",
            { { L"hresult", std::to_wstring(static_cast<long long>(titleBarResult)) } });
        DestroyWindow(state.window);
        state.window = nullptr;
        DiscardAllGraphicsResources();
        if (dragOverlayClassRegistered)
        {
            UnregisterClassW(DragOverlayWindowClassName, instance);
        }
        UnregisterClassW(WindowClassName, instance);
        const std::wstring message =
            L"Could not create the window title bar.\n\nHRESULT: "
            + std::to_wstring(static_cast<long long>(titleBarResult));
        MessageBoxW(nullptr, message.c_str(), WindowTitle, MB_OK | MB_ICONERROR);
        CoUninitialize();
        return static_cast<int>(titleBarResult);
    }

    state.animationFrameEvent = CreateEventW(nullptr, FALSE, FALSE, nullptr);
    if (state.animationFrameEvent != nullptr)
    {
        state.animationFrameThread = CreateThread(
            nullptr,
            0,
            AnimationFrameThreadMain,
            state.window,
            0,
            nullptr);
        if (state.animationFrameThread == nullptr)
        {
            CloseHandle(state.animationFrameEvent);
            state.animationFrameEvent = nullptr;
        }
    }
    Audit(
        L"application.window_created",
        {
            { L"dpi", std::to_wstring(state.dpi) },
            { L"custom_titlebar", state.customTitleBar ? L"1" : L"0" },
            { L"titlebar_hresult", std::to_wstring(static_cast<long long>(titleBarResult)) },
            { L"process_priority_raised", processPriorityRaised ? L"1" : L"0" },
            { L"drag_overlay_requested", state.dragOverlayRequested ? L"1" : L"0" },
            { L"drag_overlay_window",
                IsWindow(state.dragOverlayWindow) ? L"1" : L"0" },
            { L"dedicated_animation_thread",
                state.animationFrameThread != nullptr ? L"1" : L"0" },
        });
    SetWindowPos(
        state.window,
        nullptr,
        0,
        0,
        0,
        0,
        SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED);
    if (PreviewMode())
    {
        state.startupShowCommand = showCommand;
        state.startupRevealPending = true;
        RevealStartupWindow(L"preview");
    }
    else
    {
        // Start all backend work immediately, but do not present an empty
        // table or a transient SYNC state.  A lightweight STARTUP snapshot is
        // applied while hidden; only the following COMPLETE snapshot reveals
        // the initialized UI.  This one-shot timer is a hard upper bound
        // rather than a blocking sleep.
        state.startupShowCommand = showCommand;
        state.startupRevealPending = true;
        if (SetTimer(
                state.window,
                StartupRevealTimerId,
                StartupRevealDelayMilliseconds,
                nullptr) == 0)
        {
            RevealStartupWindow(L"timer_unavailable");
        }
        const std::wstring workspace = AllowDevelopmentBackend()
            ? DevelopmentWorkspaceDirectory()
            : ApplicationDirectory();
        state.backendWorkspace = workspace;
        if (!state.backend.Start(
                state.window,
                workspace,
                AllowDevelopmentBackend(),
                state.diagnosticsEnabled))
        {
            SetBackendError(
                L"STARTUP",
                L"",
                L"",
                L"Could not start the coordinator backend");
            Audit(
                L"backend.start_failed",
                { { L"workspace", workspace } });
            RevealStartupWindow(L"backend_start_failed");
        }
        else
        {
            Audit(
                L"backend.started",
                { { L"workspace", workspace } });
            Audit(
                L"application.window_prewarm",
                {
                    { L"maximum_delay_ms", std::to_wstring(
                        StartupRevealDelayMilliseconds) },
                });
        }
    }

    MSG message{};
    int exitCode = 0;
    for (;;)
    {
        const BOOL result = GetMessageW(&message, nullptr, 0, 0);
        if (result == 0)
        {
            exitCode = static_cast<int>(message.wParam);
            break;
        }
        if (result == -1)
        {
            const DWORD error = GetLastError();
            Audit(
                L"application.message_loop_failed",
                { { L"win32_error", std::to_wstring(error) } });
            exitCode = error == ERROR_SUCCESS ? 1 : static_cast<int>(error);
            break;
        }
        TranslateMessage(&message);
        DispatchMessageW(&message);
    }

    Audit(
        L"application.stop",
        { { L"exit_code", std::to_wstring(exitCode) } });
    state.audit.Stop();
    DiscardAllGraphicsResources();
    if (dragOverlayClassRegistered)
    {
        UnregisterClassW(DragOverlayWindowClassName, instance);
    }
    UnregisterClassW(WindowClassName, instance);
    CoUninitialize();
    return exitCode;
}

#if !defined(KOTLETKA_EMBEDDED_HOST)
int WINAPI wWinMain(
    _In_ HINSTANCE instance,
    _In_opt_ HINSTANCE,
    _In_ PWSTR commandLine,
    _In_ int showCommand)
{
    return KotletkaCoordinatorRun(instance, commandLine, showCommand);
}
#endif
