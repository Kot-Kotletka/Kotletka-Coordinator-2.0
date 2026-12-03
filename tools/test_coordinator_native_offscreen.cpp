// Real C++ protocol parser and Direct2D draw path, without HID or a visible window.
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>
#include <array>
#include <cstdint>
#include <memory>
#include <string>
#include <vector>
// Expose only the private parser implementation to this standalone test TU.
// Production headers/objects are not changed and no backend process is started.
#define private public
#include "kotletka_coordinator_backend.h"
#undef private
#include "kotletka_coordinator_backend.cpp"
#define KOTLETKA_ENABLE_TEST_HOOKS 1
#define KOTLETKA_EMBEDDED_HOST 1
#include "kotletka_coordinator_direct2d.cpp"
#include <iostream>
#include <stdexcept>

static void Require(bool condition, const char* why)
{
    if (!condition) throw std::runtime_error(why);
}

static void CheckAt(HRESULT result, int line)
{
    if (FAILED(result)) throw std::runtime_error("line " + std::to_string(line)
        + " HRESULT " + std::to_string(result));
}
#define Check(result) CheckAt((result), __LINE__)

static std::string Join(const std::vector<std::string>& fields)
{
    std::string line;
    for (const auto& field : fields)
    {
        if (!line.empty()) line += '\t';
        line += field;
    }
    return line;
}

static void CheckProtocol()
{
    std::vector<std::string> fields{
        "ROW", "UID-CAT", "1234567890-CAT", "CAT", "BARE",
        "2,13,24,35,46,57,68", "-50,-51,-52,-53,-54,-55,-56",
        "1", "LOCKED", "750", "USB-TEST", "", "0", "CONNECTED",
        "KNOWN", "LHR-TEST", "", "SEARCHING", "7", "SUPPORTED",
        "1.4.0", "4", "4", "1", "APPLIED", "4"
    };
    Require(fields.size() == 26, "v6 fixture field count");
    kotletka::BackendClient::Implementation parser;
    parser.ParseLine("SNAPSHOT\t7\t1\tCOMPLETE");
    parser.ParseLine(Join(fields));
    parser.ParseLine("END\t7");
    Require(parser.events.empty() && parser.snapshotPending, "valid CAT snapshot rejected");
    const auto& row = parser.snapshot.dongles.at(0);
    Require(row.trackerSerial == L"LHR-TEST" && row.pairingRemainingSeconds == 7,
            "tracker/pairing fields shifted");
    Require(row.syncConfigured && row.syncPhaseUs == 750 && row.usbDomain == L"USB-TEST",
            "SYNC fields shifted");
    Require(row.hopAnchor == 4 && row.hopPlanAnchor == 4 && row.hopCorrections == 1
        && row.hopRecommended == 4 && row.firmwareVersion == L"1.4.0", "hop fields shifted");
    const Dongle visible = ConvertBackendDongle(row);
    Require(visible.role == Role::Cat && visible.trackerConnected
        && visible.pairing && visible.hopAnchor == 4, "native projection lost CAT data");

    for (int invalid = 0; invalid != 3; ++invalid)
    {
        kotletka::BackendClient::Implementation rejected;
        auto malformed = fields;
        if (invalid == 0) malformed[3] = "DOG";
        if (invalid == 1) malformed.resize(32);
        if (invalid == 2) malformed[21] = "7";
        rejected.ParseLine("SNAPSHOT\t8\t1\tCOMPLETE");
        rejected.ParseLine(Join(malformed));
        rejected.ParseLine("END\t8");
        Require(!rejected.snapshotPending && !rejected.events.empty(),
                "retired/malformed row accepted");
    }
    fields[1] = "UID-STOCK";
    fields[2] = "1234567890-DYX";
    fields[3] = "STOCK";
    fields[7].clear(); fields[8] = "NOT_APPLICABLE"; fields[9].clear();
    fields[12] = "1";
    fields[19] = fields[24] = "NOT_APPLICABLE";
    for (int index : {20,21,22,23,25}) fields[static_cast<std::size_t>(index)].clear();
    kotletka::BackendClient::Implementation stock;
    stock.ParseLine("SNAPSHOT\t9\t1\tCOMPLETE");
    stock.ParseLine(Join(fields)); stock.ParseLine("END\t9");
    Require(stock.events.empty() && stock.snapshotPending, "STOCK snapshot rejected");
    kotletka::BackendClient::Implementation progress;
    progress.ParseLine("PROGRESS\tOPTIMIZE_SELECTED\tjob-1\tCalculating");
    progress.ParseLine("RESULT\tOPTIMIZE_SELECTED\tjob-1\tDone");
    Require(progress.events.size()==2 && progress.events.front().kind==L"PROGRESS"
        && progress.events.front().requestId==L"job-1" && !progress.events.front().error,
        "progress/result records are not correlated");
    Require(progress.events.front().stage.empty() && progress.events.front().stageDone==-1,
        "a plain progress line claimed a stage");
    kotletka::BackendClient::Implementation staged;
    staged.ParseLine("PROGRESS\tOPTIMIZE_SELECTED\tjob-1\tWriting\twrite\t1\t3\tUID-2\t400\t600");
    staged.ParseLine("PROGRESS\tOPTIMIZE_SELECTED\tjob-1\tWriting\twrite\t4\t3\tUID-2\t400\t600");
    staged.ParseLine("PROGRESS\tOPTIMIZE_SELECTED\tjob-1\tWriting\twrite\t1\t3\tUID-2\t600\t400");
    Require(staged.events.size()==3, "a staged progress line was dropped");
    const auto& stagedEvent=staged.events.front();
    Require(stagedEvent.stage==L"write" && stagedEvent.stageIndex==1 && stagedEvent.stageTotal==3
        && stagedEvent.stageUid==L"UID-2" && stagedEvent.stageDone==400 && stagedEvent.stageGoal==600
        && stagedEvent.message==L"Writing" && !stagedEvent.error,
        "the stage of a progress line was lost");
    for (std::size_t index : {std::size_t{1},std::size_t{2}})
        Require(staged.events[index].stage.empty() && !staged.events[index].error,
            "an impossible stage was accepted or broke the line");
}

static void SavePng(IWICBitmap* bitmap, const std::wstring& path)
{
    ComPtr<IWICStream> stream;
    Check(state.wicFactory->CreateStream(&stream));
    Check(stream->InitializeFromFilename(path.c_str(), GENERIC_WRITE));
    ComPtr<IWICBitmapEncoder> encoder;
    Check(state.wicFactory->CreateEncoder(GUID_ContainerFormatPng, nullptr, &encoder));
    Check(encoder->Initialize(stream.Get(), WICBitmapEncoderNoCache));
    ComPtr<IWICBitmapFrameEncode> frame;
    Check(encoder->CreateNewFrame(&frame, nullptr));
    Check(frame->Initialize(nullptr));
    Check(frame->WriteSource(bitmap, nullptr));
    Check(frame->Commit()); Check(encoder->Commit());
}

static void CheckNeutralPalette()
{
    for (const ThemeColor& colour : {Ink, InkSoft, Muted, MutedLight, Line,
            LineStrong, WindowFrame, Canvas, Surface, SurfaceSubtle, SurfaceMuted,
            TitleBarSurface, OnAccent, RowSelected, RowHover, StockRoleText,
            StockRoleSoft, ShadowInk, CaptionInk, ScrollbarThumb,
            ScrollbarThumbHover, ScrollbarThumbPressed,
            BusySecondaryFill, BusySecondaryBorder, BusySecondaryText})
    {
        for (std::uint32_t rgb : {colour.light, colour.dark})
        {
            Require(((rgb>>16)&255)==((rgb>>8)&255) && ((rgb>>8)&255)==(rgb&255),
                "a neutral palette token still has a colour cast");
        }
    }
    Require(Blue.light==0x2563EB && Blue.dark==0x2563EB,
        "neutral palette must preserve blue action colours");
    // Secondary buttons are gray in every state and in both themes.
    for (const ThemeColor& token : {ButtonText, ButtonOutline, ButtonOutlineActive, OutlineHover, OutlinePressed,
        RadioCheckboxBorder})
    {
        for (std::uint32_t rgb : {token.light, token.dark})
        {
            Require(((rgb>>16)&255)==((rgb>>8)&255) && ((rgb>>8)&255)==(rgb&255),
                "an outline button state has a colour cast");
        }
    }
    Require(ButtonText.light==InkSoft.light && ButtonText.dark==InkSoft.dark,
        "outline buttons must use the text colour of the table");
    Require(ButtonOutlineActive.light==ButtonOutline.light, "the light outline must not jump on press");
    const auto luminance=[](std::uint32_t rgb)
    {
        const auto linear=[rgb](int shift)
        {
            const double value=((rgb>>shift)&255)/255.0;
            return value<=0.04045 ? value/12.92 : std::pow((value+0.055)/1.055,2.4);
        };
        return 0.2126*linear(16)+0.7152*linear(8)+0.0722*linear(0);
    };
    const auto contrast=[&](std::uint32_t a,std::uint32_t b)
    {
        const double first=luminance(a),second=luminance(b);
        return (std::max(first,second)+0.05)/(std::min(first,second)+0.05);
    };
    for (bool dark : {false,true})
    {
        const auto pick=[dark](const ThemeColor& colour){ return dark ? colour.dark : colour.light; };
        for (const ThemeColor& fill : {Surface, OutlineHover, OutlinePressed})
            Require(contrast(pick(ButtonText),pick(fill))>=4.5,"outline button text lost contrast");
        for (const ThemeColor& fill : {Blue, BlueHover, BluePressed})
            Require(contrast(pick(OnAccent),pick(fill))>=4.5,"primary button text lost contrast");
        for (const ThemeColor& fill : {Surface, RowHover, RowSelected, SurfaceMuted})
            Require(contrast(pick(InkSoft),pick(fill))>=4.5,"dialog row note lost contrast");
    }
    Require(ScrollbarThumb.dark==LineStrong.dark && ScrollbarThumb.light==MutedLight.light,
        "dark scrollbar must match the table frame; light scrollbar must stay unchanged");
}

static void CheckScrollbarPixels(IWICBitmap* bitmap)
{
    const auto scrollbar=TableScrollbarGeometry();
    if(!scrollbar.visible) return;
    const float scale=state.dpi/96.0f;
    const int y=static_cast<int>(std::floor((scrollbar.thumb.top+scrollbar.thumb.bottom)*0.5f*scale));
    const int x=static_cast<int>(std::floor((scrollbar.thumb.left+scrollbar.thumb.right)*0.5f*scale));
    WICRect sample{x,y,1,1};
    std::array<BYTE,4> thumb{};
    Check(bitmap->CopyPixels(&sample,4,4,thumb.data()));
    if(DarkThemeEnabled())
    {
        sample.X=static_cast<int>(std::floor(state.layout.table.right*scale))-1;
        std::array<BYTE,4> frame{};
        Check(bitmap->CopyPixels(&sample,4,4,frame.data()));
        for(int channel=0;channel<3;++channel)
        {
            Require(std::abs(static_cast<int>(thumb[channel])-frame[channel])<=1,
                "dark scrollbar pixels differ from the table border");
            Require(std::abs(static_cast<int>(thumb[channel])-static_cast<int>(LineStrong.dark&255))<=1,
                "dark scrollbar was dimmed by opacity");
        }
    }
    else
    {
        sample.X=x-5;
        std::array<BYTE,4> background{};
        Check(bitmap->CopyPixels(&sample,4,4,background.data()));
        for(int channel=0;channel<3;++channel)
        {
            const int expected=static_cast<int>(std::lround((MutedLight.light&255)*0.42f+background[channel]*0.58f));
            Require(std::abs(static_cast<int>(thumb[channel])-expected)<=2,
                "light scrollbar appearance changed");
        }
    }
    const int edgeX=static_cast<int>(std::floor(state.layout.table.right*scale))-1;
    const int headerY=static_cast<int>(std::lround(state.layout.tableBody.top*scale))-1;
    WICRect junction{edgeX,headerY,1,1};
    std::array<BYTE,4> edge{};
    Check(bitmap->CopyPixels(&junction,4,4,edge.data()));
    const std::uint32_t border=LineStrong;
    for(int channel=0;channel<3;++channel)
    {
        Require(std::abs(static_cast<int>(edge[channel])-static_cast<int>(border&255))<=1,
            "header separator overwrote the side frame pixel");
    }
    if(scrollbar.thumb.top<=scrollbar.track.top)
    {
        for(int column=static_cast<int>(std::lround(scrollbar.thumb.left*scale));
            column<static_cast<int>(std::lround(scrollbar.thumb.right*scale));++column)
        {
            WICRect top{column,static_cast<int>(std::lround(scrollbar.track.top*scale)),1,1};
            std::array<BYTE,4> cap{},body{};
            Check(bitmap->CopyPixels(&top,4,4,cap.data()));
            top.Y+=2;
            Check(bitmap->CopyPixels(&top,4,4,body.data()));
            for(int channel=0;channel<3;++channel)
            {
                Require(std::abs(static_cast<int>(cap[channel])-body[channel])<=1,
                    "scrollbar top still has a rounded/translucent gap");
            }
        }
    }
}

static void CheckScrollbarHitAreas()
{
    const auto scrollbar=TableScrollbarGeometry();
    Require(scrollbar.visible,"hit test fixture needs scrolling");
    Require(std::abs(Width(scrollbar.thumb)-state.layout.hairline*2.0f)<0.001f,
        "painted scrollbar became wider");
    Require(std::abs(Width(scrollbar.hitTrack)-12.0f)<0.001f,
        "scrollbar grab strip has an unexpected width");
    const float y=(scrollbar.thumb.top+scrollbar.thumb.bottom)*0.5f;
    for(float x : {scrollbar.hitThumb.left+0.5f,state.layout.table.right+4.0f,
            scrollbar.hitThumb.right-0.5f})
    {
        Require(HitTestUi(D2D1::Point2F(x,y)).control==Control::ScrollbarThumb,
            "extended grab area jumps the track instead of grabbing the thumb");
    }
    Require(HitTestUi(D2D1::Point2F(scrollbar.hitTrack.right+1.0f,y)).control==Control::None,
        "scrollbar capture escaped its strip");
    Require(HitTestUi(D2D1::Point2F(state.layout.table.right+4.0f,scrollbar.track.top-1.0f)).control==Control::None,
        "scrollbar capture covers the header");
    Require(HitTestUi(D2D1::Point2F(state.layout.table.right+4.0f,scrollbar.thumb.bottom+3.0f)).control==Control::ScrollbarTrack,
        "track below the thumb cannot be clicked");
    const auto button=RowActionRectangle(0);
    Require(HitTestUi(D2D1::Point2F((button.left+button.right)*0.5f,
        (button.top+button.bottom)*0.5f)).control==Control::RowAction,
        "scrollbar capture covers a row button");
}

static void CheckNoHopPixels(IWICBitmap* bitmap)
{
    // Owner decision 2026-11-28: the hop anchor is not tinted any more. The
    // place the old 24x20 badge used to start must be plain row background.
    const float channelWidth = (state.layout.columns[4] - state.layout.columns[3]) / 7.0f;
    for (int rowIndex : {0,2,3})
    {
        const Dongle& dongle = state.presentation.dongles[static_cast<std::size_t>(rowIndex)];
        if (dongle.hopAnchor < 0 || dongle.hopAnchor >= 7) continue;
        const float centerX = state.layout.columns[3] + channelWidth*(dongle.hopAnchor+0.5f);
        const float y = RowTop(rowIndex) + state.layout.rowHeight*0.5f - 9.0f;
        WICRect pixel{static_cast<int>((centerX-10.5f)*1.25f),static_cast<int>(y*1.25f),1,1};
        std::array<BYTE,4> data{};
        Check(bitmap->CopyPixels(&pixel,4,4,data.data()));
        const std::uint32_t background = rowIndex==state.selectedRow ? RowSelected : Surface;
        Require(std::abs(static_cast<int>(data[0])-static_cast<int>(background&255))<=2
            && std::abs(static_cast<int>(data[1])-static_cast<int>((background>>8)&255))<=2
            && std::abs(static_cast<int>(data[2])-static_cast<int>((background>>16)&255))<=2,
            "a hop anchor is still tinted");
    }
}

static void CheckWindowHeightFollowsRows()
{
    MONITORINFO monitor{sizeof(monitor)};
    Require(GetMonitorInfoW(MonitorFromWindow(state.window,MONITOR_DEFAULTTONEAREST),&monitor)!=FALSE,
        "work area lookup failed");
    const RECT work=monitor.rcWork;
    const int workHeight=work.bottom-work.top;
    for (UINT dpi : {96U,120U,144U})
    {
        const auto tall=[dpi,workHeight](int rows){ return std::min(WindowHeightForRows(rows,dpi),workHeight); };
        const RECT frame{100,200,1100,200+tall(InitialVisibleRows)};
        // Opening: the dongles' own height between four and eight rows, centred.
        for (int dongles : {0,1,4,5,7,8,13})
        {
            const RECT open=WindowRectangleForRows(frame,work,dongles,dpi,true);
            const int rows=std::clamp(dongles,MinimumVisibleRows,InitialVisibleRows);
            Require(open.bottom-open.top==std::max(tall(MinimumVisibleRows),tall(rows))
                && open.left==frame.left && open.right==frame.right
                && std::abs((open.top-work.top)-(work.bottom-open.bottom))<=1,
                "the window does not open at the height of its dongles");
        }
        // Later it only grows, to eight rows at most, and keeps its top.
        const RECT five{100,work.top,1100,work.top+tall(5)};
        const RECT grown=WindowRectangleForRows(five,work,7,dpi,false);
        Require(grown.top==five.top && grown.bottom-grown.top==tall(7),"a new dongle does not get its row");
        const RECT most=WindowRectangleForRows(five,work,13,dpi,false);
        Require(most.bottom-most.top==tall(8),
            "the window grows past eight rows");
        const RECT fewer=WindowRectangleForRows(five,work,2,dpi,false);
        Require(EqualRect(&fewer,&five)!=FALSE,"the window shrinks when a dongle leaves");
        const RECT low{100,work.bottom-tall(5),1100,work.bottom};
        const RECT lifted=WindowRectangleForRows(low,work,8,dpi,false);
        Require(lifted.bottom<=work.bottom && lifted.bottom-lifted.top==tall(8),
            "a growing window leaves the work area");
    }
    // The window itself, as it opens and then gets one more dongle.
    state.dpi=96;
    state.presentation.dongles.assign(5,Dongle{});
    state.startupRevealPending=true;
    FitWindowHeightToRows();
    RECT frame{};
    GetWindowRect(state.window,&frame);
    Require(frame.bottom-frame.top==WindowHeightForRows(5,96),"the window did not open at five rows");
    state.startupRevealPending=false;
    state.presentation.dongles.assign(6,Dongle{});
    FitWindowHeightToRows();
    GetWindowRect(state.window,&frame);
    Require(frame.bottom-frame.top==WindowHeightForRows(6,96),"the window did not grow by a row");
    state.windowHeightFollowsRows=false;
    state.presentation.dongles.assign(8,Dongle{});
    FitWindowHeightToRows();
    GetWindowRect(state.window,&frame);
    Require(frame.bottom-frame.top==WindowHeightForRows(6,96),"a window sized by the user was resized");
    state.presentation.dongles.clear();
    SetWindowPos(state.window,nullptr,0,0,1500,1000,SWP_NOACTIVATE|SWP_NOZORDER);
}

static void CheckTableOnlyLayout()
{
    for (UINT dpi : {96U,120U,144U,168U,192U})
    {
        state.dpi = dpi;
        for (int rows : {MinimumVisibleRows,InitialVisibleRows})
        {
            const int clientHeight=ClientHeightForRows(rows,dpi);
            Require(SetWindowPos(state.window,nullptr,50,50,1500,clientHeight,
                SWP_NOACTIVATE|SWP_NOZORDER)!=FALSE,"sizing fixture failed");
            CalculateLayout();
            Require(std::abs(state.layout.columns[8]-state.layout.columns[7]-112.0f)<0.01f
                && std::abs(state.layout.columns[8]-state.layout.table.right)<0.01f,
                "row buttons must keep 12 DIP from the table edge and scrollbar");
            const int bodyPixels=static_cast<int>(std::lround(Height(TableBodyViewport())*dpi/96.0f));
            Require(bodyPixels==rows*ScaleLogical(LogicalTableRowHeight,dpi),
                "row-count sizing leaves a partial row or spare space");
            RECT frame{};
            Require(AdjustWindowRectExForDpi(&frame,NativeWindowStyle & ~WS_CAPTION,
                FALSE,0,dpi)!=FALSE,"native non-client metric lookup failed");
            Require(WindowHeightForRows(rows,dpi)==clientHeight+frame.bottom,
                "custom non-client height was counted twice");
        }
        for (int height : {650,850,1000})
        {
            Require(SetWindowPos(state.window,nullptr,50,50,1500,height,
                SWP_NOACTIVATE|SWP_NOZORDER) != FALSE, "test window resize failed");
            CalculateLayout();
            const auto vertical=TableVerticalPixels(dpi);
            const int contentBottom=vertical.bodyTop+1
                +static_cast<int>(state.presentation.dongles.size())*vertical.rowHeight;
            const int expectedBottom=std::min(height-vertical.pageInset,contentBottom);
            Require(std::abs(state.layout.table.bottom* dpi/96.0f-expectedBottom)<0.01f,
                "table must stop at content or the available viewport");
            Require(std::abs(state.layout.rowHeight-56.0f)<0.01f, "resize stretched rows");
            for (int delta : {-37,37})
            {
                Require(SetWindowPos(state.window,nullptr,50,50+delta,1500,height-delta,
                    SWP_NOACTIVATE|SWP_NOZORDER) != FALSE, "test top resize failed");
                CalculateLayout();
                POINT resized{0,static_cast<LONG>(std::lround(state.layout.table.bottom*dpi/96.0f))};
                ClientToScreen(state.window,&resized);
                const LONG expected=50+delta+std::min(height-delta-vertical.pageInset,contentBottom);
                Require(resized.y==expected, "top resize moved the content/viewport table anchor");
            }
        }
    }
    state.dpi=120;
    SetWindowPos(state.window,nullptr,0,0,1500,1000,SWP_NOACTIVATE|SWP_NOZORDER);
    CalculateLayout();
    const auto chrome=MotionChromeSignature();
    state.selectedRow=1;
    Require(MotionChromeSignature()==chrome, "selection must not rebuild removed detail content");
    state.selectedRow=0;
    for (int count : {0,1,3,8,13,30})
    {
        state.presentation.dongles.resize(static_cast<std::size_t>(count));
        CalculateLayout();
        state.tableScrollOffset=100000.0f;
        ClampTableScrollOffset();
        const float expected=std::max(0.0f,count*state.layout.rowHeight-Height(TableBodyViewport()));
        Require(std::abs(state.tableScrollOffset-expected)<0.01f, "scroll extent uses old panel height");
        if (count<=8)
        {
            Require(std::abs(Height(TableBodyViewport())-count*state.layout.rowHeight)<0.01f,
                "short table retained empty rows below its content");
            Require(!TableScrollbarGeometry().visible,"short table must not scroll");
            Require(HitTestUi(D2D1::Point2F(state.layout.table.right+4.0f,
                state.layout.tableBody.top+8.0f)).control==Control::None,
                "hidden scrollbar retained an outer grab zone");
        }
    }
    state.presentation.dongles=CreatePreviewDongles();
    state.tableScrollOffset=0;
    RebuildDongleIndex();
    CalculateLayout();
}

static void CheckBottomTableEdge(IWICBitmap* bitmap)
{
    const float scale=state.dpi/96.0f;
    const auto viewport=TableBodyViewport();
    const float middle=(viewport.left+viewport.right)*0.5f;
    const int lastRow=RowAtPoint(D2D1::Point2F(middle,viewport.bottom-state.layout.hairline));
    Require(lastRow>=0,"bottom edge test needs a visible row");
    const std::uint32_t fill=lastRow==state.selectedRow ? RowSelected : Surface;
    for (bool frame : {false,true})
    {
        WICRect pixel{static_cast<int>(std::lround(middle*scale)),
            static_cast<int>(std::lround((frame ? state.layout.table.bottom : viewport.bottom)*scale))-1,1,1};
        std::array<BYTE,4> data{};
        Check(bitmap->CopyPixels(&pixel,4,4,data.data()));
        const std::uint32_t expected=frame ? LineStrong : fill;
        Require(std::abs(static_cast<int>(data[0])-static_cast<int>(expected&255))<=2
            && std::abs(static_cast<int>(data[1])-static_cast<int>((expected>>8)&255))<=2
            && std::abs(static_cast<int>(data[2])-static_cast<int>((expected>>16)&255))<=2,
            frame ? "outer table border disappeared" : "extra separator remains above bottom border");
    }
}

static std::pair<int,int> CheckRoleBadgePadding(IWICBitmap* bitmap, const D2D1_RECT_F& region,
    const D2D1_POINT_2F& origin, std::uint32_t background, std::uint32_t foreground)
{
    const float scale=state.dpi/96.0f;
    WICRect area{static_cast<int>(std::floor((region.left+origin.x)*scale)),
        static_cast<int>(std::floor((region.top+origin.y)*scale)),
        static_cast<int>(std::ceil(Width(region)*scale)),
        static_cast<int>(std::ceil(Height(region)*scale))};
    const UINT stride=static_cast<UINT>(area.Width*4);
    std::vector<BYTE> pixels(static_cast<std::size_t>(stride)*area.Height);
    Check(bitmap->CopyPixels(&area,stride,static_cast<UINT>(pixels.size()),pixels.data()));
    int fillTop=area.Height,fillBottom=-1,textTop=area.Height,textBottom=-1;
    for(int y=0;y<area.Height;++y) for(int x=0;x<area.Width;++x)
    {
        const BYTE* pixel=pixels.data()+y*stride+x*4;
        int fillDifference=0,dot=0,lengthSquared=0;
        for(int channel=0;channel<3;++channel)
        {
            const int fill=(background>>(channel*8))&255;
            const int direction=static_cast<int>((foreground>>(channel*8))&255)-fill;
            fillDifference=std::max(fillDifference,std::abs(static_cast<int>(pixel[channel])-fill));
            dot+=(static_cast<int>(pixel[channel])-fill)*direction;
            lengthSquared+=direction*direction;
        }
        if(fillDifference<=1) { fillTop=std::min(fillTop,y);fillBottom=std::max(fillBottom,y); }
        if(dot*2>=lengthSquared) { textTop=std::min(textTop,y);textBottom=std::max(textBottom,y); }
    }
    Require(fillBottom>=fillTop && textBottom>=textTop,"role badge or label was not rendered");
    const int topPadding=textTop-fillTop,bottomPadding=fillBottom-textBottom;
    Require(topPadding>=2 && bottomPadding>=2,"role badge text is too close to an edge");
    // A rasterized glyph and the badge can have different pixel parity; one
    // pixel is unavoidable in that case. The old line-box centring was off by 3.
    Require(std::abs(topPadding-bottomPadding)<=1,"role badge has unequal vertical padding");
    return {area.Y+fillTop,area.Y+fillBottom};
}

static void CheckRoleBadges(const std::wstring& output)
{
    state.presentation.dongles=CreatePreviewDongles();
    for(UINT dpi : {96U,120U,144U,168U,192U}) for(Theme theme : {Theme::Light,Theme::Dark})
    {
        DiscardDeviceResources();
        state.dpi=dpi;
        currentTheme=theme;
        state.themeAnimation.value=state.themeAnimation.target=theme==Theme::Dark ? 1.0f : 0.0f;
        SetWindowPos(state.window,nullptr,0,0,ScaleLogical(1200,dpi),
            ClientHeightForRows(InitialVisibleRows,dpi),SWP_NOACTIVATE|SWP_NOZORDER);
        CalculateLayout();
        const auto stats=state.layout.stats;
        const D2D1_POINT_2F origin=D2D1::Point2F(8.0f-stats.left,8.0f-stats.top);
        const float scale=dpi/96.0f;
        ComPtr<IWICBitmap> bitmap;
        Check(state.wicFactory->CreateBitmap(static_cast<UINT>(std::ceil((Width(stats)+16.0f)*scale)),
            static_cast<UINT>(std::ceil(120.0f*scale)),GUID_WICPixelFormat32bppBGR,
            WICBitmapCacheOnLoad,&bitmap));
        const auto properties=D2D1::RenderTargetProperties(D2D1_RENDER_TARGET_TYPE_SOFTWARE,
            D2D1::PixelFormat(DXGI_FORMAT_B8G8R8A8_UNORM,D2D1_ALPHA_MODE_IGNORE),
            static_cast<float>(dpi),static_cast<float>(dpi));
        Check(state.d2dFactory->CreateWicBitmapRenderTarget(bitmap.Get(),properties,&state.target));
        Check(state.target->CreateSolidColorBrush(Color(Ink),&state.brush));
        state.target->SetTextAntialiasMode(D2D1_TEXT_ANTIALIAS_MODE_CLEARTYPE);
        state.target->BeginDraw();
        state.target->Clear(Color(Canvas));
        state.target->SetTransform(D2D1::Matrix3x2F::Translation(origin.x,origin.y));
        DrawToolbar();
        FillRect(D2D1::RectF(stats.left,stats.bottom+8.0f,stats.right,stats.bottom+64.0f),Surface);
        const float column=Width(stats)/3.0f;
        for(int index : {1,2})
        {
            const auto cell=D2D1::RectF(stats.left+index*column,stats.bottom+8.0f,
                stats.left+(index+1)*column,stats.bottom+64.0f);
            DrawRolePill(index==1 ? Role::Cat : Role::Stock,cell);
        }
        Check(state.target->EndDraw());
        SavePng(bitmap.Get(),output+L"/badges_"+std::to_wstring(dpi)
            +(theme==Theme::Dark ? L"_dark.png" : L"_light.png"));
        std::array<std::pair<int,int>,2> catEdges{};
        for(int index : {1,2})
        {
            const auto fill=static_cast<std::uint32_t>(index==1 ? CatRoleSoft : StockRoleSoft);
            const auto ink=static_cast<std::uint32_t>(index==1 ? CatRoleText : StockRoleText);
            for(bool toolbar : {true,false})
            {
                const auto region=D2D1::RectF(stats.left+index*column+3.0f,
                    toolbar ? stats.top+4.0f : stats.bottom+18.0f,
                    stats.left+(index+1)*column-3.0f,
                    toolbar ? stats.top+22.0f : stats.bottom+54.0f);
                const auto edges=CheckRoleBadgePadding(bitmap.Get(),region,origin,fill,ink);
                const std::size_t group=toolbar ? 0 : 1;
                if(index==1) catEdges[group]=edges;
                else Require(edges==catEdges[group],"CAT/STOCK badge top and bottom edges differ");
            }
        }
    }
}

static void CheckButtonChrome(const std::wstring& output)
{
    state.presentation.dongles=CreatePreviewDongles();
    state.radioDialog={};
    state.pending={};
    for(UINT dpi : {96U,120U,144U,168U,192U}) for(Theme theme : {Theme::Light,Theme::Dark})
    {
        DiscardDeviceResources();
        state.dpi=dpi;
        state.layout.hairline=96.0f/dpi;
        currentTheme=theme;
        state.themeAnimation.value=state.themeAnimation.target=theme==Theme::Dark ? 1.0f : 0.0f;
        ComPtr<IWICBitmap> bitmap;
        Check(state.wicFactory->CreateBitmap(ScaleLogical(420,dpi),ScaleLogical(248,dpi),
            GUID_WICPixelFormat32bppBGR,WICBitmapCacheOnLoad,&bitmap));
        const auto properties=D2D1::RenderTargetProperties(D2D1_RENDER_TARGET_TYPE_SOFTWARE,
            D2D1::PixelFormat(DXGI_FORMAT_B8G8R8A8_UNORM,D2D1_ALPHA_MODE_IGNORE),
            static_cast<float>(dpi),static_cast<float>(dpi));
        Check(state.d2dFactory->CreateWicBitmapRenderTarget(bitmap.Get(),properties,&state.target));
        Check(state.target->CreateSolidColorBrush(Color(Ink),&state.brush));
        state.target->SetTextAntialiasMode(D2D1_TEXT_ANTIALIAS_MODE_CLEARTYPE);
        state.buttonBusyAnimations.clear();
        state.target->BeginDraw();
        state.target->Clear(Color(Surface));
        const auto boundsFor=[](int variant,int column)
        {
            const float widths[]={104.0f,132.0f,88.0f};
            const float height=column==2 ? 30.0f : 44.0f;
            const float left=16.0f+column*136.0f;
            const float top=16.0f+variant*56.0f+(44.0f-height)*0.5f;
            return SnapToPhysicalPixels(D2D1::RectF(left,top,left+widths[column],top+height));
        };
        for(int variant=0;variant<4;++variant)
        {
            for(int column=0;column<3;++column)
            {
                const auto control=column==0 ? Control::Reset : column==1 ? Control::UnbindAll : Control::RowAction;
                const int row=column==2 ? 0 : -1;
                state.hoveredControl=variant==1 ? HitResult{control,row} : HitResult{};
                state.pressedControl=variant==2 ? HitResult{control,row} : HitResult{};
                state.pressedInside=variant==2;
                DrawButton(boundsFor(variant,column),column==0 ? L"Reset" : column==1 ? L"Unpair all" : L"Unpair",
                    variant==3,control,row);
            }
        }
        Check(state.target->EndDraw());
        Require(state.buttonCorners.atlas!=nullptr,"exact corner masks were not used");
        // Every corner pixel must be the exact area mix of canvas, outline and
        // surface. The reference is computed here, independently of the masks.
        const float scale=dpi/96.0f;
        const int radius=static_cast<int>(std::lround(8.0f*scale));
        const auto coverage=[radius](int dx,int dy,double limit)
        {
            constexpr int Grid=48;
            int inside=0;
            for(int j=0;j<Grid;++j) for(int i=0;i<Grid;++i)
            {
                const double x=radius-(dx+(i+0.5)/Grid),y=radius-(dy+(j+0.5)/Grid);
                inside+=x*x+y*y<=limit*limit ? 1 : 0;
            }
            return static_cast<double>(inside)/(Grid*Grid);
        };
        const std::uint32_t behind=Surface;
        const std::array<std::uint32_t,4> outlines={ButtonOutline,ButtonOutlineActive,ButtonOutlineActive,Blue};
        const std::array<std::uint32_t,4> surfaces={Surface,OutlineHover,OutlinePressed,Blue};
        int samples=0;
        for(int dy=0;dy<radius;++dy) for(int dx=0;dx<radius;++dx)
        {
            const double outer=coverage(dx,dy,radius),inner=coverage(dx,dy,radius-1.0);
            for(std::size_t variant=0;variant<outlines.size();++variant)
                for(int column=0;column<3;++column) for(int corner=0;corner<4;++corner)
            {
                const auto bounds=boundsFor(static_cast<int>(variant),column);
                const int x=(corner&1) ? static_cast<int>(std::lround(bounds.right*scale))-1-dx
                    : static_cast<int>(std::lround(bounds.left*scale))+dx;
                const int y=(corner&2) ? static_cast<int>(std::lround(bounds.bottom*scale))-1-dy
                    : static_cast<int>(std::lround(bounds.top*scale))+dy;
                WICRect area{x,y,1,1};
                std::array<BYTE,4> got{};
                Check(bitmap->CopyPixels(&area,4,4,got.data()));
                for(int channel=0;channel<3;++channel)
                {
                    const int shift=channel*8;
                    const auto part=[shift](std::uint32_t rgb){ return static_cast<double>((rgb>>shift)&255U); };
                    const double wanted=part(behind)*(1.0-outer)
                        +part(outlines[variant])*(outer-inner)+part(surfaces[variant])*inner;
                    // The software rasteriser samples masks up to four levels off at
                    // 192 DPI; nested D2D fills are off by thirteen and more.
                    Require(std::abs(got[static_cast<std::size_t>(channel)]-wanted)<=5.0,
                        "a button corner is not the exact mix of canvas, outline and surface");
                }
                ++samples;
            }
        }
        Require(samples==radius*radius*48,"corner coverage regression did not sample all buttons");
        SavePng(bitmap.Get(),output+L"/buttons_"+std::to_wstring(dpi)
            +(theme==Theme::Dark ? L"_dark.png" : L"_light.png"));
    }
    state.hoveredControl=state.pressedControl={};
    state.pressedInside=false;
}

// The answer of every button to the pointer: a held button looks pressed only
// while the pointer is over it, and nothing else lights up meanwhile.
static void CheckPressStates()
{
    state.presentation.dongles=CreatePreviewDongles();
    state.radioDialog={};
    state.pending={};
    const HitResult reset{Control::Reset},unbind{Control::UnbindAll},bind{Control::BindAll};
    struct State { HitResult hovered,pressed; bool inside; ThemeColor reset,unbind,bind; };
    const std::array<State,7> states={{
        {{},{},false,Surface,Surface,Blue},
        {reset,{},false,OutlineHover,Surface,Blue},
        {reset,reset,true,OutlinePressed,Surface,Blue},
        {unbind,reset,false,Surface,Surface,Blue},
        {bind,reset,false,Surface,Surface,Blue},
        {bind,{},false,Surface,Surface,BlueHover},
        {bind,bind,true,Surface,Surface,BluePressed}}};
    for(Theme theme : {Theme::Light,Theme::Dark})
    {
        DiscardDeviceResources();
        state.dpi=120;
        state.layout.hairline=96.0f/120;
        currentTheme=theme;
        state.themeAnimation.value=state.themeAnimation.target=theme==Theme::Dark ? 1.0f : 0.0f;
        ComPtr<IWICBitmap> bitmap;
        Check(state.wicFactory->CreateBitmap(600,80,GUID_WICPixelFormat32bppBGR,WICBitmapCacheOnLoad,&bitmap));
        Check(state.d2dFactory->CreateWicBitmapRenderTarget(bitmap.Get(),
            D2D1::RenderTargetProperties(D2D1_RENDER_TARGET_TYPE_SOFTWARE,
                D2D1::PixelFormat(DXGI_FORMAT_B8G8R8A8_UNORM,D2D1_ALPHA_MODE_IGNORE),120.0f,120.0f),&state.target));
        Check(state.target->CreateSolidColorBrush(Color(Ink),&state.brush));
        for(const auto& wanted : states)
        {
            state.buttonBusyAnimations.clear();
            state.hoveredControl=wanted.hovered;
            state.pressedControl=wanted.pressed;
            state.pressedInside=wanted.inside;
            state.target->BeginDraw();
            state.target->Clear(Color(Canvas));
            DrawButton(D2D1::RectF(8,8,136,52),L"Reset",false,Control::Reset);
            DrawButton(D2D1::RectF(152,8,280,52),L"Unpair all",false,Control::UnbindAll);
            DrawButton(D2D1::RectF(296,8,424,52),L"Pair all",true,Control::BindAll);
            Check(state.target->EndDraw());
            const std::array<std::uint32_t,3> fills={wanted.reset,wanted.unbind,wanted.bind};
            for(int index=0;index<3;++index)
            {
                // Inside the button, left of the label.
                WICRect area{static_cast<int>((8+index*144+4)*1.25f),38,1,1};
                std::array<BYTE,4> got{};
                Check(bitmap->CopyPixels(&area,4,4,got.data()));
                for(int channel=0;channel<3;++channel)
                {
                    const int expected=static_cast<int>((fills[static_cast<std::size_t>(index)]>>(channel*8))&255);
                    Require(std::abs(static_cast<int>(got[static_cast<std::size_t>(channel)])-expected)<=1,
                        "a button does not show the right pointer state");
                }
            }
        }
    }
    state.hoveredControl=state.pressedControl={};
    state.pressedInside=false;
}

static void CheckDrawing(const std::wstring& output)
{
    state.instance = GetModuleHandleW(nullptr);
    state.previewMode = true;
    state.customTitleBar = true;
    state.dpi = 120;
    // STATIC owns no input handlers, no caption and no WS_VISIBLE. It supplies
    // GetClientRect only; all pixels are drawn into a WIC bitmap, not the desktop.
    state.window = CreateWindowExW(0, L"STATIC", L"Offline layout dimensions",
        WS_POPUP, 0,0,1500,1000,nullptr,nullptr,state.instance,nullptr);
    Require(state.window != nullptr, "hidden geometry window failed");
    CheckWindowHeightFollowsRows();
    Check(CreateDeviceIndependentResources());
    state.presentation.dongles = CreatePreviewDongles();
    state.selectedRow = 0;
    RebuildDongleIndex();
    CheckTableOnlyLayout();
    CheckScrollbarHitAreas();
    ComPtr<IWICBitmap> bitmap;
    Check(state.wicFactory->CreateBitmap(1500,1000,GUID_WICPixelFormat32bppBGR,
        WICBitmapCacheOnLoad,&bitmap));
    auto properties = D2D1::RenderTargetProperties(D2D1_RENDER_TARGET_TYPE_SOFTWARE,
        D2D1::PixelFormat(DXGI_FORMAT_B8G8R8A8_UNORM,D2D1_ALPHA_MODE_IGNORE),120,120);
    Check(state.d2dFactory->CreateWicBitmapRenderTarget(bitmap.Get(),properties,&state.target));
    Check(state.target->CreateSolidColorBrush(Color(Ink),&state.brush));
    state.target->SetTextAntialiasMode(D2D1_TEXT_ANTIALIAS_MODE_CLEARTYPE);
    for (int variant = 0; variant < 4; ++variant)
    {
        currentTheme = variant == 1 ? Theme::Dark : Theme::Light;
        state.themeAnimation.value = variant == 1 ? 1.0f : 0.0f;
        state.themeAnimation.target = state.themeAnimation.value;
        state.motionChromeBitmapCache.bitmap.Reset();
        state.rowBitmapCache.clear();
        state.dragging = variant == 3;
        state.dragOverlayRequested = false;
        state.presentation.dongles[0].motionVisibleIntensity = variant == 2 ? 0.8f : 0.0f;
        state.presentation.dongles[0].motionTargetIntensity =
            state.presentation.dongles[0].motionVisibleIntensity;
        Check(Render());
        // Newly reclaimed space must contain rows, not the old detail card.
        WICRect reclaimed{700,900,1,1};
        std::array<BYTE,4> reclaimedPixel{};
        Check(bitmap->CopyPixels(&reclaimed,4,4,reclaimedPixel.data()));
        const std::uint32_t surface=Surface;
        Require(std::abs(static_cast<int>(reclaimedPixel[2])-static_cast<int>((surface>>16)&255))<=2
            && std::abs(static_cast<int>(reclaimedPixel[1])-static_cast<int>((surface>>8)&255))<=2
            && std::abs(static_cast<int>(reclaimedPixel[0])-static_cast<int>(surface&255))<=2,
            "former details area is not part of the table surface");
        // Verify actual text pixels in the first row, not merely successful HRESULTs.
        const int top = static_cast<int>(TableBodyViewport().top * 1.25f) + 8;
        WICRect region{25,top,1450,50};
        ComPtr<IWICBitmapLock> locked;
        Check(bitmap->Lock(&region,WICBitmapLockRead,&locked));
        UINT stride{},bytes{}; BYTE* data{};
        Check(locked->GetStride(&stride)); Check(locked->GetDataPointer(&bytes,&data));
        int ink=0;
        for (int y=0;y<region.Height;++y) for(int x=0;x<region.Width;++x)
        {
            BYTE* p=data+y*stride+x*4;
            const int total=p[0]+p[1]+p[2];
            if(variant==1 ? total>600 : total<360) ++ink;
        }
        Require(ink>200,"table text disappeared in offscreen draw/cache path");
        locked.Reset();
        CheckScrollbarPixels(bitmap.Get());
        if (variant != 2) CheckNoHopPixels(bitmap.Get());
        SavePng(bitmap.Get(),output+L"/"+
            std::array<std::wstring,4>{L"light.png",L"dark.png",L"motion.png",L"drag.png"}[variant]);
    }
    Require(state.rowBitmapBuildCount >= 13 && state.rowBitmapDrawCount > 0,
            "drag cache was not exercised");
    state.dragging = false;
    // Render exact startup/minimum viewports as well, including the final row.
    for (int rows : {InitialVisibleRows,MinimumVisibleRows})
    {
        DiscardDeviceResources();
        currentTheme=Theme::Dark;
        state.themeAnimation.value=state.themeAnimation.target=1.0f;
        const int clientHeight=ClientHeightForRows(rows,state.dpi);
        SetWindowPos(state.window,nullptr,0,0,1500,clientHeight,SWP_NOACTIVATE|SWP_NOZORDER);
        Check(state.wicFactory->CreateBitmap(1500,static_cast<UINT>(clientHeight),GUID_WICPixelFormat32bppBGR,
            WICBitmapCacheOnLoad,bitmap.ReleaseAndGetAddressOf()));
        Check(state.d2dFactory->CreateWicBitmapRenderTarget(bitmap.Get(),properties,&state.target));
        Check(state.target->CreateSolidColorBrush(Color(Ink),&state.brush));
        state.target->SetTextAntialiasMode(D2D1_TEXT_ANTIALIAS_MODE_CLEARTYPE);
        Check(Render());
        Require(std::abs(Height(TableBodyViewport())-rows*state.layout.rowHeight)<0.01f,
            "rendered viewport does not contain the exact complete row count");
        for (Theme theme : {Theme::Light,Theme::Dark})
        {
            currentTheme=theme;
            state.themeAnimation.value=state.themeAnimation.target=theme==Theme::Dark ? 1.0f : 0.0f;
            state.rowBitmapCache.clear();
            state.motionChromeBitmapCache.bitmap.Reset();
            for (bool cached : {false,true})
            {
                state.dragging=cached;
                for (bool lastPage : {false,true})
                {
                    state.tableScrollOffset=lastPage ? MaximumTableScrollOffset() : 0.0f;
                    Check(Render());
                    CheckBottomTableEdge(bitmap.Get());
                    CheckScrollbarPixels(bitmap.Get());
                }
            }
        }
        state.dragging=false;
        state.tableScrollOffset=0;
        Check(Render());
        SavePng(bitmap.Get(),output+(rows==InitialVisibleRows ? L"/startup_8_rows.png" : L"/minimum_4_rows.png"));
    }
    for (int count : {3,0})
    {
        DiscardDeviceResources();
        state.presentation.dongles.resize(static_cast<std::size_t>(count));
        state.selectedRow=count==0 ? -1 : 0;
        state.tableScrollOffset=0;
        RebuildDongleIndex();
        SetWindowPos(state.window,nullptr,0,0,1500,1000,SWP_NOACTIVATE|SWP_NOZORDER);
        Check(state.wicFactory->CreateBitmap(1500,1000,GUID_WICPixelFormat32bppBGR,
            WICBitmapCacheOnLoad,bitmap.ReleaseAndGetAddressOf()));
        Check(state.d2dFactory->CreateWicBitmapRenderTarget(bitmap.Get(),properties,&state.target));
        Check(state.target->CreateSolidColorBrush(Color(Ink),&state.brush));
        state.target->SetTextAntialiasMode(D2D1_TEXT_ANTIALIAS_MODE_CLEARTYPE);
        Check(Render());
        if (count>0) CheckBottomTableEdge(bitmap.Get());
        Require(std::abs(Height(TableBodyViewport())-count*state.layout.rowHeight)<0.01f,
            "frame must end after the last dongle");
        WICRect below{700,900,1,1};
        std::array<BYTE,4> pixel{};
        Check(bitmap->CopyPixels(&below,4,4,pixel.data()));
        const std::uint32_t canvas=Canvas;
        Require(pixel[0]==(canvas&255) && pixel[1]==((canvas>>8)&255)
            && pixel[2]==((canvas>>16)&255),"empty area must use window canvas, not table surface");
        SavePng(bitmap.Get(),output+(count==0 ? L"/empty_table.png" : L"/short_table.png"));
    }
    state.presentation.dongles=CreatePreviewDongles();
    state.selectedRow=0;
    RebuildDongleIndex();
    CalculateLayout();
    for(Theme theme : {Theme::Light,Theme::Dark}) for(bool reset : {false,true})
    {
        currentTheme=theme;
        state.themeAnimation.value=state.themeAnimation.target=theme==Theme::Dark ? 1.0f : 0.0f;
        state.rowBitmapCache.clear();
        state.motionChromeBitmapCache.bitmap.Reset();
        OpenRadioDialog(reset);
        Require(RadioSelectionCount()==0 && ActionBlocked({Control::RadioSubmit}),
            "empty selector must not submit");
        Require(state.radioDialog.entries.size()==12,"selector includes STOCK or loses CAT rows");
        Require(HitTestUi(D2D1::Point2F(20,20)).control==Control::RadioBackdrop,
            "modal click leaked to underlying controls");
        ActivateRadioDialog({Control::RadioSelectAll});
        Require(RadioSelectionCount()==11 && !ActionBlocked({Control::RadioSubmit}),
            "select-all must include only supported CATs");
        ActivateRadioDialog({Control::RadioSelectAll});
        ActivateRadioDialog({Control::RadioItem,0});
        ActivateRadioDialog({Control::RadioItem,1});
        Require(RadioSelectionCount()==2,"checkboxes changed an unrelated row");
        Check(Render());
        const auto box=RadioDialogBounds();
        Require(box.all.left==box.list.left && box.all.right==box.list.right
            && Height(box.all)==Height(RadioDialogRow(0)),
            "select-all is not aligned with the CAT rows");
        Require(std::abs(state.layout.bindAll.left-state.layout.stats.right-16.0f)<0.01f,
            "statistics did not stay next to the pairing buttons");
        Require(state.fonts.dialogTitle->GetFontSize()==16.0f
            && state.fonts.dialogBody->GetFontSize()==13.0f
            && state.fonts.dialogMeta->GetFontSize()==12.0f,
            "dialog typography lost its title/body/meta hierarchy");
        Require(box.panel.top>=0 && box.panel.bottom<=state.layout.height
            && box.list.bottom<box.submit.top && box.panel.right<=state.layout.width,
            "dialog geometry exceeds the window or footer");
        SavePng(bitmap.Get(),output+(reset ? L"/reset_" : L"/optimize_")
            +(theme==Theme::Dark ? L"dark.png" : L"light.png"));
        {
            // The same thumb as the table's: two hairlines, flush with the frame.
            const auto thumb=RadioDialogThumb();
            const auto table=TableScrollbarGeometry().thumb;
            Require(Height(thumb)>0.0f && thumb.right==box.list.right
                && std::abs(Width(thumb)-Width(table))<0.001f
                && std::abs((state.layout.table.right-table.right)-(box.panel.right-thumb.right))<0.001f,
                "the selector scrollbar differs from the table's");
            Require(Width(box.panel)<=420.01f && Height(RadioDialogRow(0))==36.0f,
                "the selector is no longer compact");
            // Rows run from edge to edge, like the table's.
            Require(RadioDialogRow(0).left==box.list.left && RadioDialogRow(0).right==box.list.right
                && std::abs(box.list.left-state.layout.hairline-box.panel.left)<0.001f
                && box.title.left==box.panel.left+20.0f && box.submit.right==box.title.right,
                "rows are inset or the title and buttons lost their common margin");
            Require(!state.radioDialog.entries[11].enabled && state.radioDialog.entries[10].enabled,
                "a CAT that cannot be chosen splits the list");
        }
        Require(RadioTitleMeta()==L"Selected 2 of 11","the header does not say how many are chosen");
        ActivateRadioDialog({Control::RadioItem,10});
        const std::wstring first=state.radioDialog.entries[0].uid;
        const std::wstring last=state.radioDialog.entries[10].uid;
        BeginRadioOperation(L"radio-test");
        Require(std::abs(Height(RadioDialogBounds().panel)-Height(box.panel))<20.0f,
            "the panel jumped when the operation started");
        state.radioDialog.resizeStartedAt=0.0;
        Require(Height(RadioDialogBounds().panel)<Height(box.panel) && RadioRows().size()==3
            && RadioDialogContentHeight()<=Height(RadioDialogBounds().list)+0.01f,
            "the running selector does not shrink to the chosen CATs");
        Require(ActionBlocked({Control::RadioCancel}) && ActionBlocked({Control::RadioSubmit})
            && ActionBlocked({Control::RadioSelectAll}) && ActionBlocked({Control::RadioItem,0}),
            "busy configuration can be repeated, edited or dismissed");
        RadioDialogKey(VK_ESCAPE);
        kotletka::BackendEvent event;
        event.kind=L"RESULT";
        event.operation=reset ? L"RESET_SELECTED" : L"OPTIMIZE_SELECTED";
        event.requestId=L"other";
        event.message=L"Another request";
        UpdateRadioDialogEvent(event);
        Require(state.radioDialog.open && state.radioDialog.busy,"an unrelated request ended the operation");
        event.requestId=L"radio-test";
        event.kind=L"PROGRESS";
        event.message=L"Checking the selected CATs";
        UpdateRadioDialogEvent(event);
        Require(state.radioDialog.busy && RadioTitleMeta().empty() && state.radioDialog.stageDone<0.0,
            "a plain progress line showed a counter or moved the bar");
        event.stage=L"check";
        event.stageTotal=4;
        UpdateRadioDialogEvent(event);
        Require(RadioTitle()==L"Checking" && RadioTitleMeta().empty() && state.radioDialog.bar==0.0,
            "the bar moved before the amount of work is known");
        state.radioDialog.startedAt=AnimationTimeSeconds()-0.8;
        Check(Render());
        if(theme==Theme::Dark && !reset) SavePng(bitmap.Get(),output+L"/optimize_check_dark.png");
        Require(RadioTitleSpins(),"nothing moves while the CATs are read");
        if(!reset)
        {
            // The calculation shows its real share, ends full, and the writing
            // starts from zero.
            const auto advance=[](double seconds)
            {
                for(int frame=0;frame<24;++frame)
                {
                    state.radioDialog.frameAt=AnimationTimeSeconds()-seconds/24.0;
                    AdvanceRadioBar();
                }
            };
            event.stage=L"plan";
            event.stageDone=430;
            event.stageGoal=434;
            UpdateRadioDialogEvent(event);
            advance(1.0);
            Require(RadioTitle()==L"Calculating" && RadioTitleMeta()==L"43%" && RadioTitleSpins(),
                "the calculation does not show its share");
            Check(Render());
            SavePng(bitmap.Get(),output+(theme==Theme::Dark ? L"/optimize_plan_dark.png"
                : L"/optimize_plan_light.png"));
            event.stageDone=event.stageGoal=1000;
            UpdateRadioDialogEvent(event);
            event.stage=L"write";
            event.stageDone=0;
            event.stageGoal=100;
            UpdateRadioDialogEvent(event);
            advance(0.24);
            Require(RadioTitle()==L"Calculating" && RadioTitleMeta()==L"100%" && RadioTitleSpins(),
                "the calculation is not shown as finished");
            state.radioDialog.planFullUntil=AnimationTimeSeconds()-0.001;
            AdvanceRadioBar();
            Require(RadioTitle()==L"Writing" && RadioTitleMeta()==L"1 of 4" && state.radioDialog.bar<0.1,
                "the writing does not start from zero");
            event.stage=L"check";
            event.stageDone=event.stageGoal=-1;
            UpdateRadioDialogEvent(event);
            state.radioDialog.bar=0.0;
        }
        event.stage=L"same";
        event.stageTotal=3;
        event.stageUid=state.radioDialog.entries[1].uid;
        event.message=state.radioDialog.entries[1].serial;
        UpdateRadioDialogEvent(event);
        Require(state.radioDialog.entries[1].step==RadioStep::Done && state.radioDialog.entries[1].unchanged
            && state.radioDialog.stage==L"check" && !RadioNothingChanged(),
            "a CAT that needs nothing is not ticked off");
        event.stage=L"write";
        event.stageIndex=1;
        event.stageUid=first;
        event.stageDone=300;
        event.stageGoal=450;
        UpdateRadioDialogEvent(event);
        Require(state.radioDialog.entries[0].step==RadioStep::Active && RadioTitleMeta()==L"2 of 3",
            "the CAT being written is not marked");
        // Inside a step the bar creeps but never reaches the next step.
        state.radioDialog.stageAt-=600.0;
        for(int frame=0;frame<200;++frame)
        {
            state.radioDialog.frameAt-=0.1;
            AdvanceRadioBar();
        }
        Require(state.radioDialog.bar>0.42 && state.radioDialog.bar<0.449,
            "the bar ran ahead of the work");
        event.stage=L"written";
        event.stageIndex=2;
        event.stageDone=event.stageGoal=600;
        event.message=L"0123456789-CAT";
        UpdateRadioDialogEvent(event);
        Require(state.radioDialog.entries[0].step==RadioStep::Checking && state.radioDialog.stage==L"write"
            && RadioSerial(state.radioDialog.entries[0])==L"0123456789",
            "a written CAT does not show its new serial or is ticked off too early");
        event.stage=L"verified";
        UpdateRadioDialogEvent(event);
        event.stage=L"write";
        event.stageUid=last;
        event.stageGoal=750;
        UpdateRadioDialogEvent(event);
        Require(state.radioDialog.entries[0].step==RadioStep::Done
            && state.radioDialog.entries[1].step==RadioStep::Done
            && state.radioDialog.entries[10].step==RadioStep::Active,
            "rows do not follow the CAT being written");
        Require(RadioTitle()==(reset ? L"Resetting" : L"Writing") && RadioTitleMeta()==L"3 of 3",
            "the running header is wrong");
        state.radioDialog.bar=0.6;
        Check(Render());
        Require(state.radioDialog.bar>=0.6 && state.radioDialog.bar<0.75,"the progress bar went back");
        SavePng(bitmap.Get(),output+(reset ? L"/reset_busy_" : L"/optimize_busy_")
            +(theme==Theme::Dark ? L"dark.png" : L"light.png"));
        event.stage=L"restore";
        UpdateRadioDialogEvent(event);
        Require(RadioTitle()==L"Restoring" && state.radioDialog.entries[0].step==RadioStep::Waiting,
            "a rolled back CAT still looks written");
        Require(state.radioDialog.bar==0.0,"the way back does not start from zero");
        // Success is one panel with the CATs and "Close", nothing on the right.
        // The work is done before the table is read again; the late OK and
        // RESULT must not disturb anything.
        event.stage=L"done";
        event.stageIndex=3;
        event.stageDone=event.stageGoal=1000;
        UpdateRadioDialogEvent(event);
        event.kind=L"OK";
        event.stage.clear();
        event.message=L"committed";
        UpdateRadioDialogEvent(event);
        Require(state.radioDialog.busy,"the full bar is not shown");
        for(int frame=0;frame<24;++frame)
        {
            state.radioDialog.frameAt=AnimationTimeSeconds()-RadioFullBarSeconds/24.0;
            AdvanceRadioBar();
        }
        Require(state.radioDialog.bar>0.995,"the bar does not reach its end");
        state.radioDialog.finishAt=AnimationTimeSeconds()-0.001;
        AdvanceRadioOperation();
        Require(state.radioDialog.open && state.radioDialog.done && !state.radioDialog.busy
            && !state.backendError && RadioTitle()==L"Done" && RadioTitleMeta().empty()
            && RadioRows().size()==3,"success is not shown as done");
        event.kind=L"RESULT";
        event.message=L"Done · CATs: 3.";
        UpdateRadioDialogEvent(event);
        Require(state.radioDialog.done && !state.backendError,"a late result changed the done state");
        Check(Render());
        SavePng(bitmap.Get(),output+(reset ? L"/reset_done_" : L"/optimize_done_")
            +(theme==Theme::Dark ? L"dark.png" : L"light.png"));
        {
            const auto close=RadioDialogBounds().submit;
            const auto list=RadioDialogBounds().list;
            Require(HitTestUi(D2D1::Point2F((close.left+close.right)*0.5f,(close.top+close.bottom)*0.5f)).control
                    ==Control::RadioSubmit
                && HitTestUi(D2D1::Point2F(list.left+30.0f,list.top+10.0f)).control==Control::RadioBackdrop
                && ActionBlocked({Control::RadioItem,0}),"the done panel is still editable");
        }
        for(auto& entry : state.radioDialog.entries) entry.unchanged=true;
        Require(RadioTitle()==L"No changes","an operation without changes claims to be one");
        RadioDialogKey(reset ? VK_ESCAPE : VK_RETURN);
        Require(!state.radioDialog.open && state.pending.actions.empty(),"the done panel did not close");
        // A failure closes it and is shown in full in the main window.
        for(const wchar_t* kind : {L"ERROR",L"FATAL",L"CLOSED"})
        {
            OpenRadioDialog(reset);
            ActivateRadioDialog({Control::RadioItem,0});
            state.radioDialog.busy=true;
            state.radioDialog.requestId=L"radio-test";
            event.kind=kind;
            event.error=true;
            if(event.kind!=L"ERROR") event.requestId.clear();
            else event.requestId=L"radio-test";
            event.message=L"The operation failed. Could not restore: 4D6655F8C3-CAT: the settings or SYNC are "
                L"not confirmed; 8DD7542E23-CAT: the write is not confirmed; "
                L"85AFF0338F-CAT: the saved settings do not match. "
                L"Check that the dongles are connected and try again.";
            UpdateRadioDialogEvent(event);
            Require(!state.radioDialog.open && state.backendError
                && state.backendErrorOperation==event.operation,
                "a failure was lost together with the selector");
            if(event.kind==L"ERROR")
            {
                Require(state.backendMessage==event.message,"the failure text changed on its way");
                Check(Render());
                DWRITE_TEXT_METRICS metrics{};
                const auto text=BackendNoticeTextRectangle();
                Check(BackendNoticeTextLayout(Width(text))->GetMetrics(&metrics));
                Require(metrics.height<=Height(text)+0.01f && Height(BackendNoticeRectangle())>62.0f
                    && BackendNoticeRectangle().top>state.layout.table.top,
                    "a long failure report is cut off");
                SavePng(bitmap.Get(),output+(theme==Theme::Dark ? L"/radio_error_dark.png"
                    : L"/radio_error_light.png"));
            }
            ClearBackendError(L"test");
            Require(std::abs(Height(BackendNoticeRectangle())-62.0f)<0.01f,"the notice kept its long height");
        }
    }
    OpenRadioDialog(false);
    ActivateRadioDialog({Control::RadioItem,0});
    ActivateRadioDialog({Control::RadioSubmit});
    Require(state.radioDialog.busy && state.radioDialog.requestId==L"preview"
        && !state.backendError && state.pending.actions.empty(),
        "preview submit must run without a message or a command");
    AdvanceRadioPreview();
    Require(state.radioDialog.stage==L"check","preview does not start with the check");
    state.radioDialog.startedAt-=3.7;
    AdvanceRadioPreview();
    Require(state.radioDialog.entries[0].step==RadioStep::Active,"preview does not show the writing");
    state.radioDialog.resizeStartedAt=0.0;
    state.radioDialog.bar=0.4;
    Check(Render());
    SavePng(bitmap.Get(),output+L"/optimize_busy_one.png");
    state.radioDialog.startedAt-=0.8;
    AdvanceRadioPreview();
    Require(state.radioDialog.entries[0].step==RadioStep::Checking && state.radioDialog.stage==L"verify",
        "preview does not finish the CAT");
    state.radioDialog.startedAt-=10.0;
    AdvanceRadioPreview();
    Require(state.radioDialog.busy && state.radioDialog.entries[0].step==RadioStep::Done
        && AnimationFramesActive(),"preview does not show the full bar");
    state.radioDialog.finishAt=AnimationTimeSeconds()-0.001;
    AdvanceRadioOperation();
    Require(state.radioDialog.done,"preview does not reach the end");
    ActivateRadioDialog({Control::RadioSubmit});
    Require(!state.radioDialog.open && state.pending.actions.empty(),"preview done panel did not close");
    OpenRadioDialog(false);
    RadioDialogKey(VK_SPACE);
    Require(RadioSelectionCount()==0,"Space acted on an invisible focus");
    RadioDialogKey(VK_TAB);
    Require(state.radioDialog.focus==-1 && state.radioDialog.keyboardFocus,
        "first Tab must reach \"Select all\"");
    RadioDialogKey(VK_TAB);
    RadioDialogKey(VK_SPACE);
    Require(RadioSelectionCount()==1,"keyboard selection failed");
    RadioDialogKey(VK_UP);
    Require(state.radioDialog.focus==-1,"Up from the first CAT must reach \"Select all\"");
    RadioDialogKey(VK_UP);
    Require(state.radioDialog.focus==-1,"arrows must stop at the top of the list");
    state.radioDialog.scroll=100000;
    ClampRadioDialogScroll();
    Require(RadioDialogRow(11).bottom<=RadioDialogBounds().list.bottom+0.01f,
        "last CAT is unreachable by scrolling");
    {
        const int count=static_cast<int>(state.radioDialog.entries.size());
        state.radioDialog.focus=RadioEligibleCount()-1;
        RadioDialogKey(VK_TAB);
        Require(state.radioDialog.focus==count,"Tab after the list must reach Cancel");
        RadioDialogKey(VK_TAB);
        Require(state.radioDialog.focus==count+1,"Tab after Cancel must reach the main button");
    }
    RadioDialogKey(VK_ESCAPE);
    Require(!state.radioDialog.open,"Escape did not close idle selector");
    CheckRoleBadges(output);
    for(UINT dpi : {96U,120U,144U,168U,192U}) for(int rows : {MinimumVisibleRows,InitialVisibleRows})
    {
        DiscardDeviceResources();
        state.dpi=dpi;
        state.titleBarHeight=ScaleLogical(static_cast<int>(LogicalTitleBarHeight),dpi);
        const int width=ScaleLogical(1000,dpi),height=ClientHeightForRows(rows,dpi);
        SetWindowPos(state.window,nullptr,0,0,width,height,SWP_NOACTIVATE|SWP_NOZORDER);
        CalculateLayout();
        OpenRadioDialog(false);
        const auto box=RadioDialogBounds();
        Require(box.panel.top>=ToDip(state.titleBarHeight) && box.panel.bottom<=state.layout.height
            && Height(box.list)>=35.9f && box.list.bottom<box.cancel.top,
            "selector clips its list or footer at minimum height/DPI");
        Require(std::abs(box.cancel.right+8.0f-box.submit.left)<0.01f
            && box.cancel.top==box.submit.top && box.cancel.bottom==box.submit.bottom,
            "Cancel must sit immediately left of the main dialog button");
        const float thumbY=(RadioDialogThumb().top+RadioDialogThumb().bottom)*0.5f;
        for(float x : {box.panel.right-3.5f,box.panel.right+7.5f})
            Require(HitTestUi(D2D1::Point2F(x,thumbY)).control==Control::RadioScroll,
                "the thin selector scrollbar is hard to grab");
        Require(HitTestUi(D2D1::Point2F(box.panel.right-4.5f,thumbY)).control==Control::RadioItem,
            "selector scrollbar grab area covers the rows");
        state.radioDialog.scrollbarDragOffset=Height(RadioDialogThumb())*0.5f;
        ScrollRadioDialogFromPointer(box.list.bottom);
        Require(RadioSelectionCount()==0 && RadioDialogRow(11).bottom<=box.list.bottom+0.01f,
            "selector thumb drag changes selection or cannot reach the last CAT");
        Check(state.wicFactory->CreateBitmap(static_cast<UINT>(width),static_cast<UINT>(height),
            GUID_WICPixelFormat32bppBGR,WICBitmapCacheOnLoad,bitmap.ReleaseAndGetAddressOf()));
        const auto dpiProperties=D2D1::RenderTargetProperties(D2D1_RENDER_TARGET_TYPE_SOFTWARE,
            D2D1::PixelFormat(DXGI_FORMAT_B8G8R8A8_UNORM,D2D1_ALPHA_MODE_IGNORE),
            static_cast<float>(dpi),static_cast<float>(dpi));
        Check(state.d2dFactory->CreateWicBitmapRenderTarget(bitmap.Get(),dpiProperties,&state.target));
        Check(state.target->CreateSolidColorBrush(Color(Ink),&state.brush));
        state.target->SetTextAntialiasMode(D2D1_TEXT_ANTIALIAS_MODE_CLEARTYPE);
        Check(Render());
        if(dpi==120) SavePng(bitmap.Get(),output+(rows==MinimumVisibleRows
            ? L"/dialog_minimum.png" : L"/dialog_startup.png"));
        state.radioDialog={};
    }
    CheckButtonChrome(output);
    CheckPressStates();
    DiscardAllGraphicsResources();
    DestroyWindow(state.window);
    state.window = nullptr;
}

int wmain(int argc, wchar_t** argv)
{
    if(argc!=2) return 2;
    CoInitializeEx(nullptr,COINIT_APARTMENTTHREADED);
    try
    {
        CheckProtocol(); CheckNeutralPalette(); CheckDrawing(argv[1]);
        std::cout << "PASS native v6 parser CAT/STOCK, malformed/retired rows rejected, "
                     "table layout/4+8 rows/top-resize at 96/120/144/168/192 DPI, "
                     "no hop tint, balanced CAT/STOCK badges, dialog footer order, single bottom border, WIC light/dark/motion/drag and row-cache\n";
        return 0;
    }
    catch(const std::exception& error)
    {
        std::cerr << error.what() << '\n';
        if(state.window) DestroyWindow(state.window);
        return 1;
    }
}
