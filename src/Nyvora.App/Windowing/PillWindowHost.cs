using Microsoft.UI;
using Microsoft.UI.Windowing;
using Microsoft.UI.Xaml;
using Nyvora.App.Services;
using Nyvora.Core.Animation;
using WinRT.Interop;
using Windows.Graphics;
using static Nyvora.App.Windowing.NativeMethods;

namespace Nyvora.App.Windowing;

/// <summary>
/// Owns everything native about the pill window: borderless popup styling, no taskbar entry,
/// no-activate behaviour while resting, top-center placement, DPI, rounded clipping and
/// reacting to display changes.
/// </summary>
internal sealed class PillWindowHost : IDisposable
{
    private const int TopMarginDip = 8;
    private const int EdgeMarginDip = 8;
    private const int MaxCornerRadiusDip = 24;

    private readonly Window _window;
    private readonly nint _hwnd;
    private readonly AppWindow _appWindow;
    private readonly SubclassProc _subclass; // field keeps the delegate alive for native callbacks
    private SizeD _size = PillAnimator.RestingSize;

    public PillWindowHost(Window window, bool alwaysOnTop)
    {
        _window = window;
        _hwnd = WindowNative.GetWindowHandle(window);
        _appWindow = AppWindow.GetFromWindowId(Win32Interop.GetWindowIdFromWindow(_hwnd));

        if (_appWindow.Presenter is OverlappedPresenter p)
        {
            p.IsResizable = false;
            p.IsMaximizable = false;
            p.IsMinimizable = false;
            p.SetBorderAndTitleBar(false, false);
            // Topmost keeps the pill above normal windows. Exclusive-fullscreen apps and games
            // are not affected by this flag (documented limitation).
            p.IsAlwaysOnTop = alwaysOnTop;
        }

        _alwaysOnTop = alwaysOnTop;

        // WS_POPUP drops caption/frame (and the minimum tracking size that comes with them);
        // WS_EX_TOOLWINDOW hides the taskbar button and Alt+Tab entry.
        var style = (long)GetWindowLongPtr(_hwnd, GWL_STYLE);
        // Not WS_VISIBLE: the window stays hidden until Show() has sized it, otherwise a slow start briefly shows a
        // default-sized blank window before the pill appears.
        style = (style & ~0x00CF0000L /* caption|sysmenu|thickframe|min|max|visible */ & ~WS_VISIBLE) | WS_POPUP;
        SetWindowLongPtr(_hwnd, GWL_STYLE, (nint)style);
        SetNoActivate(true);

        _taskbarCreated = RegisterWindowMessage("TaskbarCreated");
        _subclass = OnMessage;
        SetWindowSubclass(_hwnd, _subclass, 1, 0);
    }

    private bool _alwaysOnTop;
    private readonly uint _taskbarCreated; // sent to top-level windows when Explorer (re)starts, e.g. right after sign-in

    public void SetAlwaysOnTop(bool value)
    {
        _alwaysOnTop = value;
        if (_appWindow.Presenter is OverlappedPresenter p)
        {
            p.IsAlwaysOnTop = value;
        }

        ApplyZOrder();
    }

    /// <summary>
    /// Puts the window in (or out of) the topmost band directly. Setting the presenter's flag before the window is first
    /// shown did not always stick after a launch (the pill showed up under other windows until the setting was toggled),
    /// so this is done again once the window is visible and whenever the pill opens.
    /// </summary>
    public void ApplyZOrder() =>
        SetWindowPos(_hwnd, _alwaysOnTop ? HWND_TOPMOST : HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE);

    /// <summary>True when Windows has the window in the topmost band right now.</summary>
    public bool IsTopmost => ((long)GetWindowLongPtr(_hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST) != 0;

    private bool _restoreQueued;
    private DateTimeOffset _lastRestoreLog;

    /// <summary>
    /// Puts the pill back in the topmost band when the setting is on but the window has dropped out of it. After a
    /// restart (sign-in launch, an update, Explorer restarting) the shell or the presenter can clear the flag well after
    /// the first seconds, which is why the setting showed as on while the pill sat under other windows. Called whenever
    /// the window's position changes, when the taskbar is recreated and on a slow timer; cheap when nothing is wrong.
    /// </summary>
    public void EnsureTopmost(string why)
    {
        if (!_alwaysOnTop || IsTopmost)
        {
            return;
        }

        ApplyZOrder();
        if (DateTimeOffset.Now - _lastRestoreLog > TimeSpan.FromMinutes(1))
        {
            _lastRestoreLog = DateTimeOffset.Now;
            Log.Info($"Always on top had dropped ({why}); put back: {(IsTopmost ? "ok" : "still not topmost")}");
        }
    }

    private void QueueEnsureTopmost(string why)
    {
        if (_restoreQueued)
        {
            return;
        }

        _restoreQueued = true;
        _window.DispatcherQueue.TryEnqueue(() =>
        {
            _restoreQueued = false;
            EnsureTopmost(why);
        });
    }

    /// <summary>The largest expanded size the primary display can hold (DIPs), leaving a margin and the taskbar free.</summary>
    public SizeD AvailableSizeDip
    {
        get
        {
            var scale = Scale;
            var display = DisplayArea.Primary;
            return new SizeD(
                display.OuterBounds.Width / scale - 32,
                display.WorkArea.Height / scale - TopMarginDip - 8);
        }
    }

    public double Scale => GetDpiForWindow(_hwnd) / 96.0;

    public void Show()
    {
        Apply(_size);
        _appWindow.Show(false); // activateWindow: false -> do not steal focus on launch
        ApplyZOrder();
    }

    /// <summary>While resting the window never takes activation; an expanded pill must be able to receive keys.</summary>
    public void SetNoActivate(bool noActivate)
    {
        var ex = (long)GetWindowLongPtr(_hwnd, GWL_EXSTYLE);
        ex |= WS_EX_TOOLWINDOW;
        ex = noActivate ? ex | WS_EX_NOACTIVATE : ex & ~WS_EX_NOACTIVATE;
        SetWindowLongPtr(_hwnd, GWL_EXSTYLE, (nint)ex);
    }

    /// <summary>Gives the pill real keyboard focus (needed for typing); only call for user-initiated interaction.</summary>
    public void Focus()
    {
        SetNoActivate(false);
        if (GetForegroundWindow() == _hwnd)
        {
            return; // already the active window; re-activating on every click can disturb text selection
        }

        _window.Activate();
        SetForegroundWindow(_hwnd);
    }

    private bool _buttonWasDown;

    /// <summary>
    /// True once per mouse-button press that lands outside the pill. Polled instead of relying on
    /// Deactivated, which never fires for a window that was shown without activation or whose
    /// click-away target does not take foreground (e.g. the desktop or another topmost window).
    /// </summary>
    public bool PollClickOutside()
    {
        var down = IsDown(VK_LBUTTON) || IsDown(VK_RBUTTON) || IsDown(VK_MBUTTON);
        var pressed = down && !_buttonWasDown;
        _buttonWasDown = down;
        if (!pressed || !GetCursorPos(out var p) || !GetWindowRect(_hwnd, out var r))
        {
            return false;
        }

        return p.X < r.Left || p.X >= r.Right || p.Y < r.Top || p.Y >= r.Bottom;
    }

    private static bool IsDown(int vKey) => (GetAsyncKeyState(vKey) & 0x8000) != 0;

    public void ResetClickTracking() => _buttonWasDown = true; // ignore a press already in progress

    private double _extra;
    private bool _hasRect;
    private RectInt32 _lastRect;

    /// <summary>
    /// Sizes the window (in DIPs): the pill is centered under the top edge, and <paramref name="extraRightDip"/> adds
    /// a panel to its right (settings). The window only moves left when that would push it off the display.
    /// Unchanged geometry is skipped, so redundant frames cost nothing and cannot flicker.
    /// </summary>
    public void Apply(SizeD sizeDip, double extraRightDip = 0)
    {
        _size = sizeDip;
        _extra = extraRightDip;
        var scale = Scale;
        var area = DisplayArea.Primary.OuterBounds;

        var pillW = Math.Max(1, (int)Math.Round(sizeDip.Width * scale));
        var w = Math.Max(1, (int)Math.Round((sizeDip.Width + extraRightDip) * scale));
        var h = Math.Max(1, (int)Math.Round(sizeDip.Height * scale));
        var margin = (int)Math.Round(EdgeMarginDip * scale);

        var x = area.X + (area.Width - pillW) / 2;
        x = Math.Max(area.X + margin, Math.Min(x, area.X + area.Width - w - margin));
        var y = area.Y + (int)Math.Round(TopMarginDip * scale);

        var rect = new RectInt32(x, y, w, h);
        if (_hasRect && _lastRect.Equals(rect))
        {
            return;
        }

        _hasRect = true;
        _lastRect = rect;
        _appWindow.MoveAndResize(rect);

        var radius = (int)Math.Round(Math.Min(sizeDip.Height / 2, MaxCornerRadiusDip) * scale);
        // The system takes ownership of the region handle after a successful SetWindowRgn.
        SetWindowRgn(_hwnd, CreateRoundRectRgn(0, 0, w + 1, h + 1, radius * 2, radius * 2), true);
    }

    private const int HotkeyId = 1;
    private bool _hotkeyOn;

    /// <summary>Raised when the global shortcut is pressed anywhere in Windows.</summary>
    public event Action? HotkeyPressed;

    /// <summary>
    /// Registers the shortcut (replacing any earlier one), or releases it with null. False when another app already
    /// owns the combination; in that case no shortcut is registered.
    /// </summary>
    public bool SetHotkey(Nyvora.Core.Settings.HotkeySpec? spec)
    {
        if (_hotkeyOn)
        {
            UnregisterHotKey(_hwnd, HotkeyId);
            _hotkeyOn = false;
        }

        if (spec is not { } s)
        {
            return true;
        }

        _hotkeyOn = RegisterHotKey(_hwnd, HotkeyId, (uint)s.Modifiers | MOD_NOREPEAT, (uint)s.Key);
        return _hotkeyOn;
    }

    private nint OnMessage(nint hWnd, uint msg, nint wParam, nint lParam, nuint id, nuint refData)
    {
        if (msg == WM_HOTKEY && wParam == HotkeyId)
        {
            _window.DispatcherQueue.TryEnqueue(() => HotkeyPressed?.Invoke());
        }

        if (msg is WM_DPICHANGED or WM_DISPLAYCHANGE or WM_SETTINGCHANGE)
        {
            // Re-run placement against the (possibly new) primary display and DPI.
            _window.DispatcherQueue.TryEnqueue(() =>
            {
                _hasRect = false; // geometry may be identical in DIPs but not in pixels
                Apply(_size, _extra);
            });
        }

        if (_alwaysOnTop && (msg == WM_WINDOWPOSCHANGED || (_taskbarCreated != 0 && msg == _taskbarCreated)))
        {
            // Checked after the change is done, never inside it, so putting it back cannot loop.
            QueueEnsureTopmost(msg == WM_WINDOWPOSCHANGED ? "window moved in the z-order" : "taskbar restarted");
        }

        return DefSubclassProc(hWnd, msg, wParam, lParam);
    }

    public void Dispose()
    {
        SetHotkey(null);
        RemoveWindowSubclass(_hwnd, _subclass, 1);
        Log.Info("Window host disposed");
    }
}
