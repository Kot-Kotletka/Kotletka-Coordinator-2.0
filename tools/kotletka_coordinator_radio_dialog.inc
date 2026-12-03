// Included inside the native renderer namespace. The CAT chooser behind
// "Optimize" and "Reset": one modal panel drawn with the main window's
// palette, fonts, buttons and DPI snapping; no native MessageBox.
//
// Three states: choosing, writing, done. The list is a small copy of the main
// table: rows run from edge to edge with hairlines between them, and the thumb
// is the table's. While writing, a row says what happens to its CAT and the bar
// on the footer line shows the steps really finished, never an estimate. A
// failure closes the panel and is shown in the main window's error notice.

bool SendBackend(const std::wstring& command, const std::vector<std::wstring>& arguments);

constexpr float RadioWidth = 420.0f;
constexpr float RadioPadding = 20.0f;
constexpr float RadioTitleHeight = 52.0f;
constexpr float RadioRowHeight = 36.0f;
constexpr float RadioButtonHeight = 36.0f;
constexpr float RadioFooterHeight = 64.0f;
constexpr int RadioMaximumRows = 8;
constexpr double RadioResizeSeconds = 0.18;
constexpr double RadioFullBarSeconds = 0.45;
constexpr double RadioFullPlanSeconds = 0.25;
// A button outline is too faint for an empty checkbox.
constexpr ThemeColor RadioCheckboxBorder = MutedLight;

struct RadioDialogGeometry
{
    D2D1_RECT_F panel, title, all, list, cancel, submit;
    float footer{};
};

bool RadioChoosing()
{
    return !state.radioDialog.busy && !state.radioDialog.done;
}

// Entry indices in display order: everything while choosing, afterwards only
// the CATs the operation works on.
std::vector<int> RadioRows()
{
    std::vector<int> rows;
    const bool choosing = RadioChoosing();
    for (int index = 0; index < static_cast<int>(state.radioDialog.entries.size()); ++index)
    {
        const auto& entry = state.radioDialog.entries[static_cast<std::size_t>(index)];
        if (choosing || (entry.enabled && entry.selected)) rows.push_back(index);
    }
    return rows;
}

float RadioPanelHeight()
{
    const float available = state.layout.height - ToDip(state.titleBarHeight) - 32.0f;
    const bool choosing = RadioChoosing();
    const float chrome = RadioTitleHeight + RadioFooterHeight + (choosing ? RadioRowHeight : 0.0f);
    const float wanted = static_cast<float>(
        std::clamp(static_cast<int>(RadioRows().size()), 1, RadioMaximumRows));
    const float fit = std::max(1.0f, std::floor((available - chrome) / RadioRowHeight));
    const float height = std::min(available, chrome + std::min(wanted, fit) * RadioRowHeight);
    const auto& dialog = state.radioDialog;
    if (dialog.resizeStartedAt <= 0.0) return height;
    const float progress = static_cast<float>(std::clamp(
        (AnimationTimeSeconds() - dialog.resizeStartedAt) / RadioResizeSeconds, 0.0, 1.0));
    const float eased = 1.0f - (1.0f - progress) * (1.0f - progress) * (1.0f - progress);
    return SnapToPhysicalPixel(dialog.resizeFrom + (height - dialog.resizeFrom) * eased);
}

RadioDialogGeometry RadioDialogBounds()
{
    const float titleBar = ToDip(state.titleBarHeight);
    const float width = std::min(RadioWidth, state.layout.width - 48.0f);
    const float height = RadioPanelHeight();
    const float left = SnapToPhysicalPixel((state.layout.width - width) * 0.5f);
    const float top = SnapToPhysicalPixel(titleBar + (state.layout.height - titleBar - height) * 0.5f);
    const float right = left + width;
    const float inner = state.layout.hairline;
    RadioDialogGeometry result;
    result.panel = SnapToPhysicalPixels(D2D1::RectF(left, top, right, top + height));
    result.footer = result.panel.bottom - RadioFooterHeight;
    result.title = D2D1::RectF(left + RadioPadding, top, right - RadioPadding, top + RadioTitleHeight);
    const float body = top + RadioTitleHeight;
    result.all = D2D1::RectF(left + inner, body, right - inner,
        body + (RadioChoosing() ? RadioRowHeight : 0.0f));
    result.list = D2D1::RectF(left + inner, result.all.bottom, right - inner,
        std::max(result.all.bottom, result.footer));
    const float buttons = result.footer + (RadioFooterHeight - RadioButtonHeight) * 0.5f;
    // Both footer buttons are right-aligned; Cancel sits next to the main one.
    result.submit = D2D1::RectF(right - RadioPadding - 148.0f, buttons,
        right - RadioPadding, buttons + RadioButtonHeight);
    result.cancel = D2D1::RectF(result.submit.left - 104.0f, buttons,
        result.submit.left - 8.0f, buttons + RadioButtonHeight);
    return result;
}

float RadioDialogContentHeight()
{
    return static_cast<float>(RadioRows().size()) * RadioRowHeight;
}

void ClampRadioDialogScroll()
{
    const float maximum = std::max(0.0f,
        RadioDialogContentHeight() - Height(RadioDialogBounds().list));
    state.radioDialog.scroll = std::clamp(state.radioDialog.scroll, 0.0f, maximum);
}

D2D1_RECT_F RadioDialogRow(int index)
{
    const auto list = RadioDialogBounds().list;
    const float top = list.top + static_cast<float>(index) * RadioRowHeight
        - state.radioDialog.scroll;
    return D2D1::RectF(list.left, top, list.right, top + RadioRowHeight);
}

int RadioSelectionCount()
{
    return static_cast<int>(std::count_if(state.radioDialog.entries.begin(), state.radioDialog.entries.end(),
        [](const RadioDialogEntry& row) { return row.enabled && row.selected; }));
}

int RadioEligibleCount()
{
    return static_cast<int>(std::count_if(state.radioDialog.entries.begin(), state.radioDialog.entries.end(),
        [](const RadioDialogEntry& row) { return row.enabled; }));
}

// The thumb of the main table: same width, colours and place at the frame.
D2D1_RECT_F RadioDialogThumb()
{
    const auto list = RadioDialogBounds().list;
    const float viewport = Height(list);
    const float content = RadioDialogContentHeight();
    if (viewport <= 0.0f || content <= viewport + 0.01f) return {};
    const float height = std::min(viewport, std::max(28.0f, viewport * viewport / content));
    const float top = list.top + (viewport - height)
        * state.radioDialog.scroll / (content - viewport);
    return D2D1::RectF(list.right - 2.0f * state.layout.hairline, top, list.right, top + height);
}

// Like the table's: a 12-DIP strip, mostly outside the panel.
D2D1_RECT_F RadioDialogThumbTrack()
{
    const auto box = RadioDialogBounds();
    return D2D1::RectF(box.panel.right - 4.0f, box.list.top, box.panel.right + 8.0f, box.list.bottom);
}

void ScrollRadioDialogFromPointer(float y)
{
    const auto list = RadioDialogBounds().list;
    const auto thumb = RadioDialogThumb();
    const float travel = Height(list) - Height(thumb);
    if (Height(thumb) <= 0.0f || travel <= 0.0f) return;
    state.radioDialog.scroll = (y - list.top - state.radioDialog.scrollbarDragOffset) / travel
        * (RadioDialogContentHeight() - Height(list));
    ClampRadioDialogScroll();
}

const Dongle* RadioLiveDongle(const std::wstring& uid)
{
    for (const Dongle& dongle : state.presentation.dongles)
    {
        if (DongleKey(dongle) == uid) return &dongle;
    }
    return nullptr;
}

bool RadioDongleEligible(const Dongle& dongle)
{
    return dongle.role == Role::Cat && !dongle.readOnly && dongle.hopSupport == L"SUPPORTED";
}

std::wstring RadioEntryNote(const Dongle* live)
{
    if (live == nullptr) return L"Disconnected";
    if (live->role != Role::Cat) return L"Not a CAT";
    if (live->readOnly || live->hopSupport == L"UNSUPPORTED") return L"Firmware update needed";
    if (live->hopSupport != L"SUPPORTED") return L"Unknown firmware";
    return live->tracker.empty() ? L"No tracker" : live->tracker;
}

// While choosing, the list follows the live table: a CAT that disappears or
// loses support is unchecked and disabled, a tracker change shows at once.
// Returns true when eligibility changed, so a click that races a snapshot
// does not submit a set the user has not seen.
bool RefreshRadioDialogEntries()
{
    auto& dialog = state.radioDialog;
    if (!dialog.open || !RadioChoosing()) return false;
    bool changed = false;
    for (auto& entry : dialog.entries)
    {
        const Dongle* live = RadioLiveDongle(entry.uid);
        const bool enabled = live != nullptr && RadioDongleEligible(*live);
        if (enabled != entry.enabled)
        {
            entry.enabled = enabled;
            changed = true;
        }
        if (!enabled) entry.selected = false;
        entry.note = RadioEntryNote(live);
    }
    return changed;
}

void OpenRadioDialog(bool reset)
{
    state.radioDialog = {};
    state.radioDialog.open = true;
    state.radioDialog.reset = reset;
    for (const auto& dongle : state.presentation.dongles)
    {
        if (dongle.role != Role::Cat) continue;
        state.radioDialog.entries.push_back(
            {DongleKey(dongle), dongle.id, RadioEntryNote(&dongle), RadioDongleEligible(dongle), false});
    }
    // What cannot be chosen goes last, so a full selection is one block.
    std::stable_partition(state.radioDialog.entries.begin(), state.radioDialog.entries.end(),
        [](const RadioDialogEntry& entry) { return entry.enabled; });
    state.hoveredControl = {};
    state.pressedControl = {};
    state.hoveredRow = -1;
    InvalidateRect(state.window, nullptr, FALSE);
}

const wchar_t* RadioOperation()
{
    return state.radioDialog.reset ? L"RESET_SELECTED" : L"OPTIMIZE_SELECTED";
}

void CloseRadioDialog(const std::wstring& failure)
{
    const std::wstring operation = RadioOperation();
    const std::wstring requestId = state.radioDialog.requestId;
    state.radioDialog = {};
    state.hoveredControl = {};
    state.pressedControl = {};
    if (!failure.empty()) SetBackendError(operation, requestId, L"", failure);
    InvalidateRect(state.window, nullptr, FALSE);
}

HitResult HitTestRadioDialog(D2D1_POINT_2F point)
{
    RefreshRadioDialogEntries();
    const auto box = RadioDialogBounds();
    const auto& dialog = state.radioDialog;
    if (Height(RadioDialogThumb()) > 0.0f && Contains(RadioDialogThumbTrack(), point))
    {
        return {Control::RadioScroll};
    }
    if (dialog.done)
    {
        return Contains(box.submit, point) ? HitResult{Control::RadioSubmit} : HitResult{Control::RadioBackdrop};
    }
    if (dialog.busy) return {Control::RadioBackdrop};
    if (Contains(box.cancel, point)) return {Control::RadioCancel};
    if (Contains(box.submit, point)) return {Control::RadioSubmit};
    if (Contains(box.all, point)) return {Control::RadioSelectAll};
    if (Contains(box.list, point))
    {
        const int index = static_cast<int>(std::floor(
            (point.y - box.list.top + dialog.scroll) / RadioRowHeight));
        if (index >= 0 && index < static_cast<int>(dialog.entries.size()))
        {
            return {Control::RadioItem, index};
        }
    }
    return {Control::RadioBackdrop};
}

void ScrollRadioRowIntoView(int index)
{
    auto& dialog = state.radioDialog;
    const auto list = RadioDialogBounds().list;
    const auto row = RadioDialogRow(index);
    if (row.top < list.top) dialog.scroll -= list.top - row.top;
    else if (row.bottom > list.bottom) dialog.scroll += row.bottom - list.bottom;
    ClampRadioDialogScroll();
}

void ScrollRadioFocusIntoView()
{
    const int focus = state.radioDialog.focus;
    if (focus < 0 || focus >= static_cast<int>(state.radioDialog.entries.size())) return;
    ScrollRadioRowIntoView(focus);
}

// The operation starts: the panel shrinks to the chosen CATs.
void BeginRadioOperation(const std::wstring& requestId)
{
    auto& dialog = state.radioDialog;
    const float before = Height(RadioDialogBounds().panel);
    dialog.requestId = requestId;
    dialog.busy = true;
    dialog.stage = L"check";
    dialog.startedAt = dialog.frameAt = dialog.resizeStartedAt = AnimationTimeSeconds();
    dialog.resizeFrom = before;
    dialog.scroll = 0.0f;
    dialog.focus = RadioFocusNone;
    for (auto& entry : dialog.entries)
    {
        entry.step = RadioStep::Waiting;
        entry.unchanged = false;
    }
    state.hoveredControl = {};
    UpdateSpinnerTimer();
    // The 16-ms window timer is coarse; the panel moves with the display.
    ScheduleRowAnimationFrame();
    InvalidateRect(state.window, nullptr, FALSE);
}

void FinishRadioOperation()
{
    auto& dialog = state.radioDialog;
    dialog.busy = false;
    dialog.done = true;
    dialog.scroll = 0.0f;
    state.hoveredControl = {};
    state.pressedControl = {};
    InvalidateRect(state.window, nullptr, FALSE);
}

// One line of progress, sent after something has really happened.
void ApplyRadioStage(const std::wstring& stage, int index, int total,
    const std::wstring& uid, const std::wstring& text, int done, int goal)
{
    auto& dialog = state.radioDialog;
    if (!dialog.busy) return;
    if (stage == L"done")
    {
        // Nothing was written: there is no bar to fill.
        if (dialog.stageDone < 0.0)
        {
            FinishRadioOperation();
            return;
        }
        dialog.stageDone = dialog.stageGoal = 1.0;
        dialog.finishAt = AnimationTimeSeconds() + RadioFullBarSeconds;
        return;
    }
    // A CAT that needs nothing is only ticked off; the stage does not change.
    if (stage != L"same")
    {
        if (stage == L"restore" && dialog.stage != stage)
        {
            dialog.bar = 0.0;
            dialog.planFullUntil = 0.0;
        }
        else if (dialog.stage == L"plan" && stage != L"plan")
        {
            dialog.planFullUntil = AnimationTimeSeconds() + RadioFullPlanSeconds;
        }
        const bool row = stage == L"written" || stage == L"verified";
        if (!row) dialog.stage = stage;
        if (!row) dialog.stageIndex = index;
        dialog.stageTotal = total;
        dialog.stageDone = done / 1000.0;
        dialog.stageGoal = goal / 1000.0;
        dialog.stageAt = AnimationTimeSeconds();
    }
    for (auto& entry : dialog.entries)
    {
        if (stage == L"restore")
        {
            entry.step = RadioStep::Waiting;
            entry.unchanged = false;
        }
        if (uid.empty() || entry.uid != uid) continue;
        if (stage == L"write") entry.step = RadioStep::Active;
        if (stage == L"written" || stage == L"verified" || stage == L"same")
        {
            // The tick comes with the verification, so the last one and the
            // end of the bar are one moment.
            entry.step = stage == L"written" ? RadioStep::Checking : RadioStep::Done;
            entry.unchanged = stage == L"same";
            // A new ID changes the serial at once.
            if (!text.empty()) entry.serial = text;
        }
    }
    const auto rows = RadioRows();
    for (int row = 0; row < static_cast<int>(rows.size()); ++row)
    {
        if (dialog.entries[static_cast<std::size_t>(rows[static_cast<std::size_t>(row)])].step
            == RadioStep::Active)
        {
            ScrollRadioRowIntoView(row);
        }
    }
    InvalidateRect(state.window, nullptr, FALSE);
}

// At every finished step the bar is exactly where the work is. Inside a step it
// only creeps towards the next one and never reaches it ahead of time.
void AdvanceRadioBar()
{
    auto& dialog = state.radioDialog;
    const double now = AnimationTimeSeconds();
    const double step = std::clamp(now - dialog.frameAt, 0.0, 0.1);
    dialog.frameAt = now;
    if (dialog.planFullUntil > 0.0 && now >= dialog.planFullUntil)
    {
        dialog.planFullUntil = 0.0;
        dialog.bar = 0.0;
    }
    const bool full = dialog.planFullUntil > 0.0 || dialog.stageDone >= 1.0;
    if (dialog.stageDone < 0.0) return;
    const double target = full ? 1.0 : dialog.stageDone + (dialog.stageGoal - dialog.stageDone)
        * 0.85 * (1.0 - std::exp(-std::max(0.0, now - dialog.stageAt)));
    const double rate = dialog.planFullUntil > 0.0 ? 30.0 : full ? 18.0 : 10.0;
    if (target > dialog.bar) dialog.bar += (target - dialog.bar) * (1.0 - std::exp(-step * rate));
}

bool RadioNothingChanged()
{
    const auto& entries = state.radioDialog.entries;
    return std::none_of(entries.begin(), entries.end(), [](const RadioDialogEntry& entry)
        { return entry.enabled && entry.selected && !entry.unchanged; });
}

bool RadioPlanning()
{
    return state.radioDialog.stage == L"plan" || state.radioDialog.planFullUntil > 0.0;
}

// Nothing in the list moves, so the title shows that the work goes on.
bool RadioTitleSpins()
{
    const auto& dialog = state.radioDialog;
    if (!dialog.busy || dialog.finishAt > 0.0) return false;
    return RadioPlanning() || std::none_of(dialog.entries.begin(), dialog.entries.end(),
        [](const RadioDialogEntry& entry)
        { return entry.step == RadioStep::Active || entry.step == RadioStep::Checking; });
}

std::wstring RadioTitle()
{
    const auto& dialog = state.radioDialog;
    if (RadioChoosing()) return dialog.reset ? L"Reset CAT settings" : L"Optimize CATs";
    if (dialog.done) return RadioNothingChanged() ? L"No changes" : L"Done";
    if (RadioPlanning()) return L"Calculating";
    if (dialog.stage == L"write") return dialog.reset ? L"Resetting" : L"Writing";
    return dialog.stage == L"restore" ? L"Restoring" : L"Checking";
}

std::wstring RadioTitleMeta()
{
    const auto& dialog = state.radioDialog;
    if (RadioChoosing())
    {
        return RadioEligibleCount() == 0 ? std::wstring()
            : L"Selected " + std::to_wstring(RadioSelectionCount())
                + L" of " + std::to_wstring(RadioEligibleCount());
    }
    if (dialog.done) return L"";
    if (RadioPlanning())
    {
        // The number is the bar, so it stops where the calculation stops.
        return std::to_wstring(static_cast<int>(std::clamp(dialog.bar, 0.0, 1.0) * 100.0 + 0.5)) + L"%";
    }
    if (dialog.stage != L"write" || dialog.stageTotal == 0) return L"";
    return std::to_wstring(std::min(dialog.stageIndex + 1, dialog.stageTotal))
        + L" of " + std::to_wstring(dialog.stageTotal);
}

// Preview only: the same stages on a clock, no backend and no devices.
void AdvanceRadioPreview()
{
    auto& dialog = state.radioDialog;
    if (!PreviewMode() || !dialog.busy || dialog.finishAt > 0.0 || dialog.requestId != L"preview") return;
    constexpr double check = 0.4;
    constexpr double each = 0.8;
    constexpr double verify = 0.5;
    const double plan = dialog.reset ? 0.0 : 3.0;
    const auto rows = RadioRows();
    const int total = static_cast<int>(rows.size());
    const double begin = check + plan;
    const double elapsed = AnimationTimeSeconds() - dialog.startedAt;
    const int index = std::min(total, static_cast<int>((elapsed - begin) / each));
    if (elapsed >= begin + each * total + verify)
    {
        ApplyRadioStage(L"verified", total, total,
            dialog.entries[static_cast<std::size_t>(rows.back())].uid, L"", 1000, 1000);
        ApplyRadioStage(L"done", total, total, L"", L"", 1000, 1000);
    }
    else if (elapsed < begin)
    {
        // The calculation in forty steps.
        const int done = static_cast<int>((elapsed - check) / plan * 40.0) * 25;
        if (elapsed < check) ApplyRadioStage(L"check", 0, total, L"", L"", -1, -1);
        else ApplyRadioStage(L"plan", 0, total, L"", L"", done, done + 25);
    }
    else if (dialog.stage != L"write" || dialog.stageIndex != index)
    {
        // A step is announced once, as the backend does.
        if (dialog.stage == L"verify") return;
        if (index > 0)
        {
            const auto& uid = dialog.entries[static_cast<std::size_t>(rows[static_cast<std::size_t>(index - 1)])].uid;
            ApplyRadioStage(L"written", index, total, uid, L"", (index * 100 - 10) * 10 / total, index * 1000 / total);
            if (index < total)
            {
                ApplyRadioStage(L"verified", index, total, uid, L"", index * 1000 / total, index * 1000 / total);
            }
        }
        if (index == total)
        {
            ApplyRadioStage(L"verify", total, total, L"", L"", (total * 100 - 10) * 10 / total, 1000);
            return;
        }
        ApplyRadioStage(L"write", index, total,
            dialog.entries[static_cast<std::size_t>(rows[static_cast<std::size_t>(index)])].uid,
            L"", index * 1000 / total, ((index + 1) * 100 - 10) * 10 / total);
    }
}

void AdvanceRadioOperation()
{
    AdvanceRadioPreview();
    auto& dialog = state.radioDialog;
    if (dialog.busy && dialog.finishAt > 0.0 && AnimationTimeSeconds() >= dialog.finishAt)
    {
        FinishRadioOperation();
    }
}

void ActivateRadioDialog(const HitResult& hit)
{
    if (ActionBlocked(hit)) return;
    auto& dialog = state.radioDialog;
    dialog.keyboardFocus = false;
    if (hit.control == Control::RadioCancel || (hit.control == Control::RadioSubmit && dialog.done))
    {
        CloseRadioDialog();
        return;
    }
    if (!RadioChoosing()) return;
    if (hit.control == Control::RadioItem)
    {
        auto& entry = dialog.entries[static_cast<std::size_t>(hit.row)];
        entry.selected = !entry.selected;
        dialog.focus = hit.row;
    }
    else if (hit.control == Control::RadioSelectAll)
    {
        const bool select = std::any_of(dialog.entries.begin(), dialog.entries.end(),
            [](const RadioDialogEntry& row) { return row.enabled && !row.selected; });
        for (auto& row : dialog.entries) if (row.enabled) row.selected = select;
        dialog.focus = -1;
    }
    else if (hit.control == Control::RadioSubmit)
    {
        // A snapshot that changed eligibility since the last paint is shown
        // first; the user confirms the set they can see.
        if (RefreshRadioDialogEntries())
        {
            InvalidateRect(state.window, nullptr, FALSE);
            return;
        }
        std::vector<std::wstring> selected;
        for (const auto& row : dialog.entries)
        {
            if (row.enabled && row.selected) selected.push_back(row.uid);
        }
        if (selected.empty()) return;
        if (PreviewMode())
        {
            // UI testing never changes device truth or touches the backend.
            BeginRadioOperation(L"preview");
        }
        else if (SendBackend(RadioOperation(), selected))
        {
            BeginRadioOperation(state.pending.actions.back().requestId);
        }
        else
        {
            // A backend that could not be restarted has already said so.
            CloseRadioDialog(state.backend.Running()
                ? L"Could not send the command. Nothing was changed." : L"");
        }
    }
    InvalidateRect(state.window, nullptr, FALSE);
}

// Focus order: "Select all", enabled CATs, then (Tab only) Cancel and the
// main button.
std::vector<int> RadioFocusOrder(bool listOnly)
{
    const auto& entries = state.radioDialog.entries;
    const int count = static_cast<int>(entries.size());
    std::vector<int> order;
    if (RadioEligibleCount() > 0) order.push_back(-1);
    for (int index = 0; index < count; ++index)
    {
        if (entries[static_cast<std::size_t>(index)].enabled) order.push_back(index);
    }
    if (!listOnly)
    {
        order.push_back(count);
        order.push_back(count + 1);
    }
    return order;
}

void MoveRadioFocus(int step, bool listOnly)
{
    auto& dialog = state.radioDialog;
    const auto order = RadioFocusOrder(listOnly);
    if (order.empty()) return;
    const int size = static_cast<int>(order.size());
    const auto found = std::find(order.begin(), order.end(), dialog.focus);
    int position = 0;
    if (found == order.end())
    {
        position = step > 0 ? 0 : size - 1;
    }
    else if (listOnly)
    {
        // Arrows stop at the ends of the list; Tab wraps around the dialog.
        position = std::clamp(static_cast<int>(found - order.begin()) + step, 0, size - 1);
    }
    else
    {
        position = (static_cast<int>(found - order.begin()) + step + size) % size;
    }
    dialog.focus = order[static_cast<std::size_t>(position)];
    dialog.keyboardFocus = true;
    ScrollRadioFocusIntoView();
}

void RadioDialogKey(WPARAM key)
{
    auto& dialog = state.radioDialog;
    if (dialog.busy) return;
    if (dialog.done)
    {
        if (key == VK_ESCAPE || key == VK_RETURN || key == VK_SPACE)
        {
            ActivateRadioDialog({Control::RadioSubmit});
        }
        return;
    }
    const int count = static_cast<int>(dialog.entries.size());
    if (key == VK_ESCAPE)
    {
        ActivateRadioDialog({Control::RadioCancel});
        return;
    }
    if (key == VK_TAB)
    {
        MoveRadioFocus((GetKeyState(VK_SHIFT) & 0x8000) ? -1 : 1, false);
    }
    else if (key == VK_UP || key == VK_DOWN)
    {
        MoveRadioFocus(key == VK_UP ? -1 : 1, true);
    }
    else if (key == VK_SPACE || key == VK_RETURN)
    {
        // Nothing happens until a control visibly has the focus.
        if (dialog.focus == RadioFocusNone) return;
        const HitResult hit = dialog.focus == -1 ? HitResult{Control::RadioSelectAll}
            : dialog.focus == count ? HitResult{Control::RadioCancel}
            : dialog.focus == count + 1 ? HitResult{Control::RadioSubmit}
            : HitResult{Control::RadioItem, dialog.focus};
        ActivateRadioDialog(hit);
        if (dialog.open && RadioChoosing()) dialog.keyboardFocus = true;
    }
    InvalidateRect(state.window, nullptr, FALSE);
}

void UpdateRadioDialogEvent(const kotletka::BackendEvent& event)
{
    if (!state.radioDialog.busy) return;
    // A lost backend ends the operation whatever request it names. Its own
    // message replaces this one unless the backend restarts by itself.
    const bool lost = event.kind == L"FATAL" || event.kind == L"CLOSED";
    const bool ours = event.requestId == state.radioDialog.requestId
        && event.operation == RadioOperation();
    if (lost)
    {
        CloseRadioDialog(L"The operation was interrupted. Check the selected CATs.");
    }
    else if (ours && event.error)
    {
        CloseRadioDialog(event.message.empty()
            ? L"The operation was interrupted. Check the selected CATs." : event.message);
    }
    else if (ours && (event.kind == L"OK" || event.kind == L"RESULT"))
    {
        if (state.radioDialog.finishAt <= 0.0) FinishRadioOperation();
    }
    else if (ours && event.kind == L"PROGRESS" && !event.stage.empty())
    {
        ApplyRadioStage(event.stage, event.stageIndex, event.stageTotal,
            event.stageUid, event.message, event.stageDone, event.stageGoal);
    }
}

void DrawRadioCheckbox(const D2D1_RECT_F& row, bool selected, bool enabled, bool partial = false)
{
    const auto check = SnapToPhysicalPixels(D2D1::RectF(row.left + RadioPadding,
        row.top + (Height(row) - 18) * 0.5f, row.left + RadioPadding + 18.0f,
        row.top + (Height(row) + 18) * 0.5f));
    if (selected || partial)
    {
        FillRound(check, 5.0f, Blue);
    }
    else
    {
        FillRound(check, 5.0f, enabled ? Surface : SurfaceMuted);
        StrokeRound(check, 5.0f, enabled ? RadioCheckboxBorder : LineStrong, state.layout.hairline);
    }
    if (selected)
    {
        DrawingTarget()->DrawLine(D2D1::Point2F(check.left + 4, check.top + 9),
            D2D1::Point2F(check.left + 7.5f, check.top + 12.5f), Brush(OnAccent), 1.5f);
        DrawingTarget()->DrawLine(D2D1::Point2F(check.left + 7.5f, check.top + 12.5f),
            D2D1::Point2F(check.right - 4, check.top + 5), Brush(OnAccent), 1.5f);
    }
    else if (partial)
    {
        FillRound(D2D1::RectF(check.left + 4, check.top + 8, check.right - 4, check.top + 10), 1, OnAccent);
    }
}

void DrawRadioTick(const D2D1_RECT_F& row, std::uint32_t color, float width)
{
    const float left = SnapToPhysicalPixel(row.left + RadioPadding);
    const float top = SnapToPhysicalPixel(row.top + (Height(row) - 18.0f) * 0.5f);
    DrawingTarget()->DrawLine(D2D1::Point2F(left + 4.0f, top + 9.0f),
        D2D1::Point2F(left + 7.5f, top + 12.5f), Brush(color), width);
    DrawingTarget()->DrawLine(D2D1::Point2F(left + 7.5f, top + 12.5f),
        D2D1::Point2F(left + 14.0f, top + 5.0f), Brush(color), width);
}

// The serial without the suffix every row would repeat.
std::wstring RadioSerial(const RadioDialogEntry& entry)
{
    std::wstring serial = entry.serial;
    const std::wstring suffix = L"-CAT";
    if (serial.size() > suffix.size()
        && serial.compare(serial.size() - suffix.size(), suffix.size(), suffix) == 0)
    {
        serial.resize(serial.size() - suffix.size());
    }
    return serial;
}

void DrawRadioText(const std::wstring& text, const D2D1_RECT_F& row, std::uint32_t color)
{
    DrawTextBlock(text, D2D1::RectF(row.left + RadioPadding + 30.0f, row.top, row.right - 190.0f, row.bottom),
        state.fonts.dialogBody.Get(), color);
}

void DrawRadioNote(const std::wstring& text, const D2D1_RECT_F& row, std::uint32_t color)
{
    DrawTextBlock(text, D2D1::RectF(row.right - 190.0f, row.top, row.right - RadioPadding, row.bottom),
        state.fonts.dialogMeta.Get(), color, DWRITE_TEXT_ALIGNMENT_TRAILING);
}

void DrawRadioChoice(const RadioDialogEntry& entry, int index, const D2D1_RECT_F& row, bool nothingHeld)
{
    const bool checked = entry.enabled && entry.selected;
    const bool pressed = entry.enabled && state.pressedInside
        && Matches(state.pressedControl, Control::RadioItem, index);
    const bool hovered = entry.enabled && nothingHeld
        && Matches(state.hoveredControl, Control::RadioItem, index);
    if (pressed) FillRect(row, SurfaceMuted);
    else if (checked) FillRect(row, RowSelected);
    else if (hovered) FillRect(row, RowHover);
    DrawRadioCheckbox(row, checked, entry.enabled);
    DrawRadioText(RadioSerial(entry), row, entry.enabled ? Ink : Muted);
    DrawRadioNote(entry.note, row, Muted);
}

void DrawRadioWork(const RadioDialogEntry& entry, const D2D1_RECT_F& row)
{
    const auto& dialog = state.radioDialog;
    const D2D1_POINT_2F icon = D2D1::Point2F(
        SnapToPhysicalPixel(row.left + RadioPadding) + 9.0f, (row.top + row.bottom) * 0.5f);
    if (dialog.done || entry.step == RadioStep::Done)
    {
        DrawRadioTick(row, Success, 1.75f);
        DrawRadioText(RadioSerial(entry), row, Ink);
        if (!dialog.done)
        {
            DrawRadioNote(entry.unchanged ? L"unchanged"
                : dialog.reset ? L"reset" : L"written", row, Muted);
        }
        return;
    }
    if (!RadioPlanning() && (entry.step == RadioStep::Active || entry.step == RadioStep::Checking))
    {
        FillRect(row, RowSelected);
        DrawSpinner(icon, InkSoft);
        DrawRadioText(RadioSerial(entry), row, Ink);
        DrawRadioNote(entry.step == RadioStep::Checking ? L"checking"
            : dialog.reset ? L"resetting" : L"writing", row, InkSoft);
        return;
    }
    // There is a queue only while the CATs are written one after another.
    if (dialog.stage != L"write" || RadioPlanning())
    {
        DrawRadioText(RadioSerial(entry), row, Ink);
        return;
    }
    FillRound(D2D1::RectF(icon.x - 2.0f, icon.y - 2.0f, icon.x + 2.0f, icon.y + 2.0f), 2.0f, MutedLight);
    DrawRadioText(RadioSerial(entry), row, Muted);
    DrawRadioNote(L"queued", row, Muted);
}

void DrawRadioDialog()
{
    if (!state.radioDialog.open) return;
    RefreshRadioDialogEntries();
    ClampRadioDialogScroll();
    const auto& dialog = state.radioDialog;
    if (dialog.busy) AdvanceRadioBar();
    const auto box = RadioDialogBounds();
    const auto rows = RadioRows();
    const bool choosing = RadioChoosing();
    const bool nothingHeld = state.pressedControl.control == Control::None;
    const float hairline = state.layout.hairline;
    const int count = static_cast<int>(rows.size());
    FillRect(D2D1::RectF(0, ToDip(state.titleBarHeight), state.layout.width, state.layout.height),
        0x000000, DarkThemeEnabled() ? 0.48f : 0.24f);
    DrawPanel(box.panel, LineStrong);
    D2D1_RECT_F title = box.title;
    if (RadioTitleSpins())
    {
        // The spinner stands in the column of the row icons.
        DrawSpinner(D2D1::Point2F(SnapToPhysicalPixel(title.left) + 9.0f,
            (title.top + title.bottom) * 0.5f), InkSoft);
        title.left += 30.0f;
    }
    DrawTextBlock(RadioTitle(), title, state.fonts.dialogTitle.Get(), Ink);
    DrawTextBlock(RadioTitleMeta(), box.title, state.fonts.dialogMeta.Get(), Muted, DWRITE_TEXT_ALIGNMENT_TRAILING);
    DrawHairlineHorizontal(box.list.left, box.list.right, box.title.bottom - hairline, Line);

    if (choosing)
    {
        const int eligible = RadioEligibleCount();
        const int selected = RadioSelectionCount();
        const bool usable = eligible > 0;
        const bool pressed = usable && state.pressedInside
            && Matches(state.pressedControl, Control::RadioSelectAll);
        const bool hovered = usable && nothingHeld
            && Matches(state.hoveredControl, Control::RadioSelectAll);
        if (pressed || hovered) FillRect(box.all, pressed ? SurfaceMuted : RowHover);
        DrawRadioCheckbox(box.all, usable && selected == eligible, usable,
            selected > 0 && selected < eligible);
        DrawRadioText(L"Select all", box.all, usable ? Ink : Muted);
        DrawHairlineHorizontal(box.list.left, box.list.right, box.all.bottom - hairline, Line);
    }

    DrawingTarget()->PushAxisAlignedClip(box.list, D2D1_ANTIALIAS_MODE_PER_PRIMITIVE);
    for (int index = 0; index < count; ++index)
    {
        const auto row = RadioDialogRow(index);
        if (row.bottom <= box.list.top || row.top >= box.list.bottom) continue;
        const auto& entry = dialog.entries[static_cast<std::size_t>(rows[static_cast<std::size_t>(index)])];
        if (choosing) DrawRadioChoice(entry, index, row, nothingHeld);
        else DrawRadioWork(entry, row);
        // The footer line closes the list; no second line right above it.
        if (index + 1 < count && row.bottom < box.list.bottom - hairline * 0.5f)
        {
            DrawHairlineHorizontal(row.left, row.right, row.bottom - hairline, Line);
        }
        if (choosing && dialog.keyboardFocus && dialog.focus == index)
        {
            StrokeRound(D2D1::RectF(row.left + 4.0f, row.top + 3.0f, row.right - 4.0f, row.bottom - 4.0f),
                6, Blue, 1.5f);
        }
    }
    const auto thumb = RadioDialogThumb();
    if (Height(thumb) > 0.0f)
    {
        // Flush ends, as in the main table.
        const float radius = Width(thumb) * 0.5f;
        D2D1_RECT_F paint = thumb;
        if (paint.top <= box.list.top) paint.top -= radius;
        if (paint.bottom >= box.list.bottom) paint.bottom += radius;
        DrawScrollbarThumb(paint, radius,
            nothingHeld && Matches(state.hoveredControl, Control::RadioScroll),
            dialog.scrollbarDragging);
    }
    DrawingTarget()->PopAxisAlignedClip();
    if (count == 0)
    {
        DrawTextBlock(L"No CATs found", box.list, state.fonts.dialogBody.Get(),
            Muted, DWRITE_TEXT_ALIGNMENT_CENTER);
    }

    DrawHairlineHorizontal(box.list.left, box.list.right, box.footer, Line);
    if (dialog.busy)
    {
        const float height = SnapToPhysicalPixel(2.0f);
        float from = box.list.left;
        float to = from + Width(box.list) * static_cast<float>(std::clamp(dialog.bar, 0.0, 1.0));
        if (dialog.stageDone < 0.0)
        {
            // How much there is to do is not known yet: a segment that travels.
            const float turn = static_cast<float>(std::fmod(
                std::max(0.0, AnimationTimeSeconds() - dialog.startedAt), 1.4) / 1.4);
            const float head = from + Width(box.list) * 1.3f * turn;
            from = std::max(box.list.left, head - Width(box.list) * 0.3f);
            to = std::min(box.list.right, head);
        }
        FillRect(D2D1::RectF(box.list.left, box.footer, box.list.right, box.footer + height), Line);
        if (to > from) FillRect(D2D1::RectF(from, box.footer, to, box.footer + height), Blue);
    }

    const std::wstring mainLabel = dialog.reset ? L"Reset" : L"Optimize";
    const auto drawDisabled = [](const D2D1_RECT_F& button, const std::wstring& label,
        std::uint32_t outline, std::uint32_t surface)
    {
        FillButtonShape(SnapToPhysicalPixels(button), SnapToPhysicalPixel(8.0f), outline, surface);
        DrawTextBlock(label, button, state.fonts.bodyMedium.Get(), Muted, DWRITE_TEXT_ALIGNMENT_CENTER);
    };
    if (dialog.done)
    {
        DrawButton(box.submit, L"Close", true, Control::RadioSubmit);
        return;
    }
    if (dialog.busy)
    {
        drawDisabled(box.cancel, L"Cancel", LineStrong, Surface);
        drawDisabled(box.submit, mainLabel, SurfaceMuted, SurfaceMuted);
        return;
    }
    DrawButton(box.cancel, L"Cancel", false, Control::RadioCancel);
    if (ActionBlocked({Control::RadioSubmit}))
    {
        drawDisabled(box.submit, mainLabel, SurfaceMuted, SurfaceMuted);
    }
    else
    {
        DrawButton(box.submit, mainLabel, true, Control::RadioSubmit);
    }
    if (!dialog.keyboardFocus) return;
    if (dialog.focus == -1)
    {
        StrokeRound(D2D1::RectF(box.all.left + 4.0f, box.all.top + 3.0f, box.all.right - 4.0f, box.all.bottom - 4.0f),
            6, Blue, 1.5f);
    }
    else if (dialog.focus == count || dialog.focus == count + 1)
    {
        const auto& target = dialog.focus == count ? box.cancel : box.submit;
        StrokeRound(D2D1::RectF(target.left - 3.0f, target.top - 3.0f,
            target.right + 3.0f, target.bottom + 3.0f), 10.0f, Blue, 1.5f);
    }
}
