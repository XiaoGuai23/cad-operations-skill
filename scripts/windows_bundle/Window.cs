using System;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Text;
using System.IO;
using System.IO.MemoryMappedFiles;
using System.Threading;
using System.Windows.Forms;

internal sealed class InstallerWindow : Form
{
    private enum Stage { Ready, Busy, Complete, Failed }
    private Stage stage;
    private readonly bool upgrade;
    private readonly int sizeMb;
    private readonly Func<Action<int, string>, bool, string> install;
    private bool repair;
    private readonly string appRoot, version;
    private readonly ActionButton primary, secondary;
    private readonly TextBox details;
    private readonly LinkLabel douyin;
    private readonly System.Windows.Forms.Timer tick;
    private Process studioProcess;
    private MemoryMappedFile readySignal;
    private string studioUrl;
    private readonly Icon windowIcon;
    private readonly Font buttonFont, detailFont;
    private readonly object gate = new object();
    private const int W = 788, H = 508, PanelWidth = 306, X = 348, ContentWidth = 398;
    private float zoom;
    private int run, nextPercent, percent;
    private string nextStep, step, note;
    private bool finished, failed, closeAttempt;
    private Bitmap illustration;

    private static readonly Color Ink = Color.FromArgb(19, 35, 59);
    private static readonly Color Quiet = Color.FromArgb(83, 101, 126);
    private static readonly Color Blue = Color.FromArgb(24, 91, 219);
    private static readonly Color Mist = Color.FromArgb(235, 243, 255);
    private const string Chinese = "Microsoft YaHei UI";
    private const string Latin = "Segoe UI";

    public InstallerWindow(string version, bool upgrade, int sizeMb,
        Func<Action<int,string>,bool,string> install, string appRoot)
    {
        if (install == null) throw new ArgumentNullException("install");
        this.version = (version ?? "").Trim().TrimStart('v', 'V');
        this.upgrade = upgrade;
        this.sizeMb = sizeMb;
        this.install = install;
        this.appRoot = Path.GetFullPath(appRoot);
        Text = upgrade ? "CAD Skill 更新程序" : "CAD Skill 安装程序";
        windowIcon = Brand.WindowIcon();
        Icon = windowIcon;
        FormBorderStyle = FormBorderStyle.FixedSingle;
        MaximizeBox = false;
        StartPosition = FormStartPosition.Manual;
        AutoScaleMode = AutoScaleMode.None;
        BackColor = Color.White;
        SetStyle(ControlStyles.AllPaintingInWmPaint | ControlStyles.UserPaint |
            ControlStyles.OptimizedDoubleBuffer | ControlStyles.ResizeRedraw, true);

        Rectangle area = Screen.FromPoint(Cursor.Position).WorkingArea;
        using (Graphics g = CreateGraphics()) zoom = Math.Max(1f, g.DpiX / 96f);
        // Keep the close button and action visible on small laptops at high DPI.
        float fit = Math.Min((area.Width - 36f) / W, (area.Height - 88f) / H);
        zoom = Math.Max(.65f, Math.Min(zoom, fit));
        ClientSize = new Size(Px(W), Px(H));
        // The first device context may create the handle before ClientSize is set.
        // Centre the final outer bounds on the monitor used for the fit calculation.
        Location = new Point(area.Left + Math.Max(0, (area.Width - Width) / 2),
            area.Top + Math.Max(0, (area.Height - Height) / 2));
        buttonFont = new Font(Chinese, 16f * zoom, FontStyle.Bold, GraphicsUnit.Pixel);
        detailFont = new Font(Chinese, 14f * zoom, FontStyle.Regular, GraphicsUnit.Pixel);

        primary = new ActionButton(true, zoom);
        secondary = new ActionButton(false, zoom);
        primary.Font = secondary.Font = buttonFont;
        primary.TabIndex = 0;
        secondary.TabIndex = 1;
        primary.Click += OnPrimary;
        secondary.Click += OnSecondary;
        details = new TextBox();
        details.TabIndex = 2;
        details.Multiline = true;
        details.WordWrap = true;
        details.ReadOnly = true;
        details.ScrollBars = ScrollBars.Vertical;
        details.BorderStyle = BorderStyle.None;
        details.Font = detailFont;
        details.ForeColor = Ink;
        details.ShortcutsEnabled = true;
        Controls.AddRange(new Control[] { primary, secondary, details });
        douyin = Contact("作者抖音号", BuildInfo.Douyin);

        tick = new System.Windows.Forms.Timer();
        tick.Interval = 70;
        tick.Tick += OnTick;
        ShowPage(Stage.Ready, "");
    }

    private int Px(float n) { return (int)Math.Round(n * zoom); }
    private Rectangle Box(float x, float y, float w, float h)
    {
        return new Rectangle(Px(x), Px(y), Px(w), Px(h));
    }

    private string Verb { get { return upgrade ? "更新" : "安装"; } }

    private LinkLabel Contact(string label, string value)
    {
        string text = label + "  " + value;
        var link = new LinkLabel {
            Bounds = Box(18, 356, PanelWidth - 36, 44), TabIndex = 3,
            Visible = false, Font = detailFont, BackColor = Color.White,
            ForeColor = Ink, LinkColor = Blue, TextAlign = ContentAlignment.MiddleCenter,
            Text = text + "   复制", AccessibleName = "复制" + label + " " + value
        };
        link.LinkArea = new LinkArea(text.Length + 3, 2);
        link.LinkClicked += delegate {
            try
            {
                Clipboard.SetText(value);
                link.Text = text + "   已复制";
                link.LinkArea = new LinkArea(text.Length + 3, 3);
            }
            catch (System.Runtime.InteropServices.ExternalException)
            {
                MessageBox.Show(this, "剪贴板正忙，请稍后重试。也可从安装目录的使用说明.txt 复制号码。",
                    "复制失败", MessageBoxButtons.OK, MessageBoxIcon.Information);
            }
        };
        link.Leave += delegate {
            link.Text = text + "   复制";
            link.LinkArea = new LinkArea(text.Length + 3, 2);
        };
        Controls.Add(link);
        return link;
    }

    private void ShowPage(Stage page, string message)
    {
        stage = page;
        note = (message ?? "").Trim();
        bool complete = stage == Stage.Complete, error = stage == Stage.Failed;
        bool more = complete || error;
        bool hasNote = more && note.Length > 0;
        SuspendLayout();
        douyin.Visible = complete;
        if (complete && illustration != null)
        {
            illustration.Dispose();
            illustration = null;
        }
        primary.Visible = stage != Stage.Busy;
        primary.Enabled = stage != Stage.Busy;
        primary.Text = complete ? "打开 CAD Studio" : error ? "重试" : "一键" + Verb;
        primary.Bounds = Box(X, more ? 368 : 427, more ? ContentWidth : 181, 48);
        primary.Arrow = !error;
        secondary.Visible = more || page == Stage.Ready;
        secondary.Text = !more ? "一键修复并更新" : complete ? "打开安装目录" : "关闭";
        secondary.Bounds = more ? Box(X, 428, ContentWidth, 46) : Box(X+193, 427, 205, 48);
        details.Visible = hasNote;
        details.BackColor = error ? Color.FromArgb(255, 243, 241) : Color.FromArgb(255, 249, 230);
        details.Bounds = Box(X + 15, 256, ContentWidth - 30, 71);
        details.AccessibleName = error ? "错误信息" : "需要手动核对";
        details.Text = note.Replace("\r\n", "\n").Replace('\r', '\n').Replace("\n", "\r\n");
        details.Select(0, 0);
        AcceptButton = stage == Stage.Busy ? null : primary;
        // Return does not launch Studio when the installer finishes in the background.
        if (complete) AcceptButton = null;
        AccessibleName = Text;
        AccessibleDescription = !more
            ? "10 个技能，离线 DWG 转绘，SOLIDWORKS 工作树，保留个人设置。安装位置 " + appRoot
            : (error ? Verb + "未完成。" : Verb + "完成。"+(hasNote ? "请先核对下方提示。" : "请重新打开 Codex 并新建会话。")) + note;
        if (hasNote || complete) ActiveControl = null;
        else if (stage != Stage.Busy) ActiveControl = primary;
        ResumeLayout(false);
        Invalidate(true);
    }

    private void OnPrimary(object sender, EventArgs args)
    {
        if (stage == Stage.Complete) OpenTarget(true);
        else if (stage != Stage.Busy) BeginInstall();
    }

    private void OnSecondary(object sender, EventArgs args)
    {
        if (stage == Stage.Ready) { repair = true; BeginInstall(); }
        else if (stage == Stage.Complete) OpenTarget(false);
        else if (stage != Stage.Busy) Close();
    }

    // Only explicit clicks on a completed installation can reach this function.
    private void OpenTarget(bool studio)
    {
        try
        {
            if (studio && studioProcess != null)
            {
                if (!studioProcess.HasExited)
                {
                    if (studioUrl != null)
                        using (Process browser = Process.Start(new ProcessStartInfo(studioUrl) { UseShellExecute = true })) { }
                    return;
                }
                ForgetStudio();
            }
            string target = studio ? Path.Combine(appRoot, "CAD Studio.exe") : appRoot;
            if (studio ? !File.Exists(target) : !Directory.Exists(target))
                throw new FileNotFoundException("未找到" + (studio ? " CAD Studio。" : "安装目录。"));
            ProcessStartInfo psi = new ProcessStartInfo(target);
            psi.UseShellExecute = !studio;
            psi.WorkingDirectory = appRoot;
            if (!studio)
            {
                using (Process p = Process.Start(psi)) { }
                return;
            }
            string token = Guid.NewGuid().ToString("N");
            readySignal = MemoryMappedFile.CreateNew(@"Local\CADStudio-" + token, 4);
            psi.EnvironmentVariables["CAD_STUDIO_READY_ID"] = token;
            studioProcess = Process.Start(psi);
            primary.Enabled = false;
            primary.Text = "正在启动工作台，请保留服务窗口";
            tick.Interval = 400;
            tick.Start();
        }
        catch (Exception ex)
        {
            if (studio && studioProcess == null) ForgetStudio();
            string hint = studio && studioUrl != null ? "\n请将以下地址复制到浏览器\n" + studioUrl : "";
            MessageBox.Show(this, ex.Message + hint, "无法打开", MessageBoxButtons.OK, MessageBoxIcon.Warning);
        }
    }

    // Disposing a process handle never stops the user's workbench.
    private void ForgetStudio()
    {
        tick.Stop();
        if (studioProcess != null) studioProcess.Dispose();
        if (readySignal != null) readySignal.Dispose();
        studioProcess = null;
        readySignal = null;
        studioUrl = null;
    }

    private void CheckStudio()
    {
        if (studioProcess.HasExited)
        {
            ForgetStudio();
            primary.Text = "工作台已退出，点击重新启动";
            primary.Enabled = true;
            return;
        }
        if (readySignal == null) return;
        int port;
        using (var view = readySignal.CreateViewAccessor()) port = view.ReadInt32(0);
        if (port < 1 || port > 65535) return;
        readySignal.Dispose();
        readySignal = null;
        studioUrl = "http://127.0.0.1:" + port + "/studio";
        primary.Text = "重新打开工作台  ·  127.0.0.1:" + port;
        primary.Enabled = true;
    }

    private void BeginInstall()
    {
        if (stage == Stage.Busy || stage == Stage.Complete) return;
        int id;
        lock (gate)
        {
            id = ++run;
            nextPercent = percent = 0;
            nextStep = step = "正在准备" + Verb + "文件";
            failed = finished = closeAttempt = false;
        }
        ShowPage(Stage.Busy, "");
        tick.Start();
        try
        {
            if (!ThreadPool.QueueUserWorkItem(delegate
            {
                string result;
                bool error = false;
                try
                {
                    result = install(delegate(int progress, string status)
                    {
                        lock (gate)
                        {
                            if (id != run || finished) return;
                            nextPercent = Math.Max(0, Math.Min(progress, 100));
                            if (!String.IsNullOrWhiteSpace(status))
                                nextStep = status.Trim().Replace('\r', ' ').Replace('\n', ' ');
                        }
                    }, repair);
                }
                catch (Exception ex)
                {
                    result = String.IsNullOrWhiteSpace(ex.Message) ? "请检查可用空间和安装目录权限。" : ex.Message;
                    error = true;
                }
                lock (gate)
                {
                    if (id != run) return;
                    nextStep = result;
                    failed = error;
                    finished = true;
                }
            }))
                throw new InvalidOperationException("暂时无法启动安装任务，请重试。");
        }
        catch (Exception ex)
        {
            tick.Stop();
            ShowPage(Stage.Failed, ex.Message);
        }
    }

    // Only the UI timer touches controls. Bursty progress updates share one slot.
    private void OnTick(object sender, EventArgs args)
    {
        if (stage == Stage.Complete && studioProcess != null)
        {
            CheckStudio();
            return;
        }
        bool done, error;
        lock (gate)
        {
            if (stage != Stage.Busy || (!finished && nextPercent == percent && nextStep == step)) return;
            percent = nextPercent;
            step = nextStep;
            done = finished;
            error = failed;
        }
        if (done)
        {
            tick.Stop();
            ShowPage(error ? Stage.Failed : Stage.Complete, step);
        }
        else
        {
            AccessibleDescription = step + " " + percent.ToString() + "%";
            Invalidate(Box(X - 2, 349, ContentWidth + 4, 145));
        }
    }

    protected override void OnFormClosing(FormClosingEventArgs e)
    {
        if (stage == Stage.Busy && e.CloseReason == CloseReason.UserClosing)
        {
            e.Cancel = true;
            closeAttempt = true;
            Invalidate();
        }
        base.OnFormClosing(e);
    }

    protected override bool ProcessCmdKey(ref Message msg, Keys keyData)
    {
        if (keyData == Keys.Escape) { Close(); return true; }
        return base.ProcessCmdKey(ref msg, keyData);
    }

    protected override void Dispose(bool disposing)
    {
        if (disposing)
        {
            if (tick != null)
            {
                ForgetStudio();
                tick.Dispose();
            }
            if (illustration != null) illustration.Dispose();
            if (windowIcon != null) windowIcon.Dispose();
            if (buttonFont != null) buttonFont.Dispose();
            if (detailFont != null) detailFont.Dispose();
        }
        base.Dispose(disposing);
    }

    private static void Type(Graphics g, string text, string face, float size, bool bold,
        Color color, RectangleF r, StringAlignment align)
    {
        using (var font = new Font(face, size, bold ? FontStyle.Bold : FontStyle.Regular, GraphicsUnit.Pixel))
        using (var ink = new SolidBrush(color))
        using (var fmt = new StringFormat(StringFormat.GenericTypographic))
        {
            fmt.FormatFlags = StringFormatFlags.NoWrap;
            fmt.Trimming = StringTrimming.EllipsisCharacter;
            fmt.LineAlignment = StringAlignment.Center;
            fmt.Alignment = align;
            g.DrawString(text ?? "", font, ink, r, fmt);
        }
    }

    private static void WriteLine(Graphics g, string s, float size, bool bold, Color c, int x, int y, int w, int h)
    {
        Type(g, s, Chinese, size, bold, c, new RectangleF(x, y, w, h), StringAlignment.Near);
    }

    protected override void OnPaint(PaintEventArgs e)
    {
        base.OnPaint(e);
        Graphics g = e.Graphics;
        g.SmoothingMode = SmoothingMode.AntiAlias;
        g.TextRenderingHint = TextRenderingHint.AntiAliasGridFit;
        if (illustration == null)
        {
            illustration = new Bitmap(Px(PanelWidth), Px(H));
            using (Graphics art = Graphics.FromImage(illustration))
            {
                art.SmoothingMode = SmoothingMode.AntiAlias;
                art.TextRenderingHint = TextRenderingHint.AntiAliasGridFit;
                art.ScaleTransform(zoom, zoom);
                Blueprint(art);
            }
        }
        g.DrawImageUnscaled(illustration, 0, 0);
        GraphicsState save = g.Save();
        g.ScaleTransform(zoom, zoom);
        if (stage == Stage.Ready || stage == Stage.Busy) PaintSetup(g);
        else PaintResult(g);
        g.Restore(save);
    }

    private void PaintSetup(Graphics g)
    {
        bool busy = stage == Stage.Busy;
        string heading = (busy ? "正在" : "") + Verb + " CAD Skill";
        WriteLine(g, heading, 29, true, Ink, X, 29, ContentWidth, 47);
        WriteLine(g, busy ? "安装程序正在处理本机文件，请保持窗口打开。" :
                "使用独立 Python，不修改系统 PATH 或桌面 CAD。", 14, false, Quiet, X, 78, ContentWidth, 26);
        Feature(g, 0, 130, "10 个技能与启动入口", "修复已识别的旧快捷方式和 MCP 命令，保留备份");
        Feature(g, 1, 197, "双引擎离线转绘", "LibreDWG 与 ACadSharp 可自动切换，并回读核对");
        Feature(g, 2, 264, "SOLIDWORKS 工作树", "编辑草图和特征，可连接已打开的 SOLIDWORKS");
        using (var line = new Pen(Color.FromArgb(225, 231, 240)))
            g.DrawLine(line, X, 333, X + ContentWidth, 333);
        if (busy)
        {
            WriteLine(g, step, 15, true, Ink, X, 361, ContentWidth - 64, 31);
            Type(g, percent.ToString() + "%", Latin, 17, true, Blue,
                new RectangleF(X+ContentWidth-64, 361, 64, 31), StringAlignment.Far);
            FillRounded(g, new RectangleF(X, 406, ContentWidth, 9), 5, Mist);
            if (percent > 0)
                FillRounded(g, new RectangleF(X, 406, ContentWidth * percent / 100f, 9), 5, Blue);
            WriteLine(g, closeAttempt ? "请等待" + Verb + "结束后再关闭窗口。" :
                "完成后可直接打开 CAD Studio。", 13, false, closeAttempt ? Color.FromArgb(155, 90, 8) : Quiet,
                X, 435, ContentWidth, 25);
        }
        else
        {
            WriteLine(g, "安装位置", 13, true, Ink, X, 336, 120, 25);
            string size = sizeMb > 0 ? "预计占用 " + sizeMb.ToString("N0") + " MB" : "当前用户";
            Type(g, size, Chinese, 13, false, Quiet,
                new RectangleF(X + 122, 336, ContentWidth-122, 25), StringAlignment.Far);
            using (var font = new Font(Chinese, 13, FontStyle.Regular, GraphicsUnit.Pixel))
            using (var brush = new SolidBrush(Quiet))
            using (var fmt = new StringFormat(StringFormat.GenericTypographic))
            {
                fmt.LineAlignment = StringAlignment.Center;
                fmt.Trimming = StringTrimming.EllipsisPath;
                fmt.FormatFlags = StringFormatFlags.NoWrap;
                g.DrawString(appRoot, font, brush, new RectangleF(X, 360, ContentWidth, 25), fmt);
                WriteLine(g, "修复会备份并清理重复入口，更新 Codex 全局 CAD 指引。", 13, false, Quiet, X, 391, ContentWidth, 26);
            }
        }
    }

    private static void FillRounded(Graphics g, RectangleF r, int radius, Color c)
    {
        using (var b = new SolidBrush(c))
        using (var path = Brand.Rounded(r, radius)) g.FillPath(b, path);
    }

    private static void Feature(Graphics g, int n, int y, string heading, string body)
    {
        FillRounded(g, new RectangleF(X, y+1, 44, 44), 11, Mist);
        GraphicsState save = g.Save();
        g.TranslateTransform(X + 10, y+11);
        using (var p = new Pen(Blue, 1.7f))
        {
            p.StartCap = p.EndCap = LineCap.Round;
            p.LineJoin = LineJoin.Round;
            if (n == 0)
            {
                g.DrawPolygon(p, new Point[] { new Point(2, 7), new Point(12, 2), new Point(22, 7), new Point(12, 12) });
                for (int j = 12; j < 18; j+=5)
                    g.DrawLines(p, new Point[] { new Point(2, j), new Point(12,j+5), new Point(22,j) });
            }
            if (n == 1)
            {
                g.DrawLines(p, new Point[] { new Point(3,7), new Point(21,7), new Point(16,2) });
                g.DrawLine(p, 21, 7, 16.5f, 11.5f);
                g.DrawLines(p, new Point[] { new Point(21,17), new Point(3,17), new Point(8,22) });
                g.DrawLine(p, 3, 17, 7.5f, 12.5f);
            }
            if (n == 2)
            {
                g.DrawRectangle(p, 2, 2, 7, 6);
                g.DrawLines(p, new Point[] { new Point(5,8), new Point(5,20), new Point(13,20) });
                g.DrawLine(p, 5, 11, 13, 11);
                g.DrawRectangle(p, 13, 8, 8, 6);
                g.DrawRectangle(p, 13, 17, 8, 6);
            }
        }
        g.Restore(save);
        WriteLine(g, heading, 16, true, Ink, X+59, y-4, ContentWidth-59, 27);
        WriteLine(g, body, 13.5f, false, Quiet, X+59, y+21, ContentWidth-59, 26);
    }

    private void PaintResult(Graphics g)
    {
        bool error = stage == Stage.Failed;
        bool hasNote = !String.IsNullOrWhiteSpace(note);
        int cx = X + ContentWidth / 2;
        int top = hasNote ? 37 : 88;
        Color accent = error ? Color.FromArgb(188, 61, 38) : Color.FromArgb(0, 132, 100);
        using (var b = new SolidBrush(error ? Color.FromArgb(255, 239, 236) : Color.FromArgb(225, 248, 240)))
            g.FillEllipse(b, cx-36, top, 72, 72);
        using (var pen = new Pen(accent, 4))
        {
            pen.StartCap = pen.EndCap = LineCap.Round;
            pen.LineJoin = LineJoin.Round;
            if (error)
            {
                g.DrawLine(pen, cx, top+21, cx, top+39);
                g.DrawLine(pen, cx, top+49, cx, top+50);
            }
            else g.DrawLines(pen, new Point[] {new Point(cx-15,top+36),new Point(cx-5,top+46),new Point(cx+16,top+25)});
        }
        Type(g, Verb + (error ? "未完成" : "完成"), Chinese, 28, true, Ink,
            new RectangleF(X, top+87, ContentWidth, 40), StringAlignment.Center);
        Type(g, error ? "请按下方提示处理后重试。" : (hasNote ? "请先核对下方提示，再使用相关功能。" : "重新打开 Codex 并新建会话，即可使用技能。"),
            Chinese, 14, false, Quiet, new RectangleF(X, top+134, ContentWidth, 31), StringAlignment.Center);
        if (hasNote)
        {
            FillRounded(g, new RectangleF(X, 218, ContentWidth, 121), 9, details.BackColor);
            WriteLine(g, error ? "错误信息" : "需要手动核对", 14, true, error ? accent : Color.FromArgb(137, 85, 8),
                X+15, 224, ContentWidth-30, 26);
        }
        else
        {
            Type(g, "开始菜单可打开 CAD Skill Shell 或 CAD Studio。", Chinese, 14, false, Quiet,
                new RectangleF(X, top+162, ContentWidth, 29), StringAlignment.Center);
        }
    }

    private void Blueprint(Graphics g)
    {
        var bounds = new Rectangle(0, 0, PanelWidth+1, H+1);
        using (var wash = new LinearGradientBrush(bounds, Color.FromArgb(11, 39, 101),
            Color.FromArgb(22, 91, 217), 66f))
        {
            ColorBlend blend = new ColorBlend();
            blend.Colors = new [] { Color.FromArgb(12, 37, 90), Color.FromArgb(23, 83, 189), Color.FromArgb(12, 57, 161) };
            blend.Positions = new [] { 0f, .62f, 1f };
            wash.InterpolationColors = blend;
            g.FillRectangle(wash, bounds);
        }
        using (var grid = new Pen(Color.FromArgb(19, 204, 229, 255), .75f))
        {
            for (int x = 3; x <= PanelWidth; x += 25) g.DrawLine(grid, x, 0, x, H);
            for (int y = 4; y <= H; y += 25) g.DrawLine(grid, 0, y, PanelWidth, y);
        }
        Brand.Symbol(g, new RectangleF(25, 31, 40, 40), false);
        Type(g, "CAD Skill", Latin, 24, true, Color.White, new RectangleF(74, 29, 202, 42), StringAlignment.Near);
        GraphicsState part = g.Save();
        if (stage == Stage.Complete)
        {
            g.TranslateTransform(PanelWidth * .06f, 0);
            g.ScaleTransform(.88f, .88f);
        }
        DrawPart(g);
        g.Restore(part);
        Color pale = Color.FromArgb(213, 232, 255);
        using (var sep = new Pen(Color.FromArgb(74, 207, 228, 255)))
            g.DrawLine(sep, 31, 429, PanelWidth-31, 429);
        Type(g, "Windows  x64", Latin, 14, false, pale, new RectangleF(31, 442, 106, 37), StringAlignment.Near);
        Type(g, version.Length > 0 ? "v" + version : "", Latin, 14, false, pale,
            new RectangleF(138, 442, PanelWidth - 169, 37), StringAlignment.Far);
    }

    private static RectangleF Ring(float x, float y, float radius)
    { return new RectangleF(x-radius, y-radius*.55f, radius*2, radius*1.1f); }

    private static void Cylinder(Graphics g, Pen edge, float x, float y, float radius, float depth)
    {
        RectangleF top = Ring(x,y,radius);
        RectangleF bottom = Ring(x,y+depth,radius);
        using (var side = new GraphicsPath())
        {
            side.AddArc(top, 180, -180);
            side.AddArc(bottom, 0, 180);
            side.CloseFigure();
            using (var glaze = new LinearGradientBrush(new PointF(top.Left,0), new PointF(top.Right,0),
                Color.FromArgb(29, 93, 195), Color.FromArgb(10, 56, 148)))
            {
                var b = new ColorBlend();
                b.Positions = new [] {0f, .14f, .39f, .77f, 1f};
                b.Colors = new [] { Color.FromArgb(21, 83, 188), Color.FromArgb(61, 150, 233),
                    Color.FromArgb(36, 108, 216), Color.FromArgb(13, 67, 172), Color.FromArgb(38, 105, 207) };
                glaze.InterpolationColors = b;
                g.FillPath(glaze, side);
            }
            g.DrawPath(edge, side);
        }
        using (var metal = new LinearGradientBrush(new PointF(top.Left, top.Bottom),
            new PointF(top.Right, top.Top), Color.FromArgb(36, 100, 203), Color.FromArgb(52, 132, 229)))
            g.FillEllipse(metal, top);
        g.DrawEllipse(edge, top);
    }

    private static void Bore(Graphics g, Pen edge, float x, float y, float radius)
    {
        RectangleF r = Ring(x,y,radius);
        using (var interior = new LinearGradientBrush(new PointF(r.Left, r.Top), new PointF(r.Right, r.Bottom),
            Color.FromArgb(17, 53, 135), Color.FromArgb(23, 99, 208)))
            g.FillEllipse(interior, r);
        g.DrawEllipse(edge,r);
    }

    private static void Diameter(Graphics g, float x, float y, string number, Pen ink)
    {
        g.DrawEllipse(ink, x, y-4.6f, 9.2f, 9.2f);
        g.DrawLine(ink, x-.3f, y+5.5f, x+9.5f, y-5.5f);
        Type(g, number, Latin, 13, false, Color.White, new RectangleF(x+11, y-11, 39, 21), StringAlignment.Near);
    }

    private static void DrawPart(Graphics g)
    {
        const float x = 153, y = 249, radius = 108;
        using (var edge = new Pen(Color.FromArgb(231, 245, 255), 1.3f))
        using (var fine = new Pen(Color.FromArgb(183, 221, 251), .85f))
        using (var dash = new Pen(Color.FromArgb(173, 187, 228, 255), .9f))
        using (var dim = new Pen(Color.FromArgb(220, 241, 255), 1f))
        {
            dash.DashPattern = new float[] { 12, 4, 2, 4 };
            Cylinder(g, edge, x, y+3, radius, 31);
            g.DrawArc(fine, Ring(x,y+30,radius), 0, 180);
            using (var top = new SolidBrush(Color.FromArgb(44, 121, 216)))
                g.FillEllipse(top, Ring(x,y,radius-4));
            g.DrawEllipse(fine, Ring(x,y,radius-4));
            g.DrawEllipse(dash, Ring(x,y,85));
            // Equal bolt spacing on the pitch circle, drawn behind the boss.
            for (int i=0; i<8; ++i)
            {
                double angle = (i+.5) * Math.PI / 4;
                float bx = x + 85f * (float)Math.Cos(angle);
                float by = y + 85f * .55f * (float)Math.Sin(angle);
                Bore(g,edge,bx,by,10);
                g.DrawEllipse(fine,Ring(bx,by,12));
            }
            Cylinder(g,fine,x,y-4,62,5);
            Cylinder(g,edge,x,y-56,58,51);
            g.DrawEllipse(fine,Ring(x,y-57,54));
            Bore(g,edge,x,y-57,36);
            g.DrawEllipse(fine,Ring(x,y-57,39));
            g.DrawLine(dash,x,119,x,347);
            g.DrawLine(dash,x-82,y-57,x+82,y-57);
            // True diameter at the shoulder and flange. Do not rely on symbol fonts.
            g.DrawLines(dim, new PointF[] {new PointF(177,177), new PointF(211,132), new PointF(259,132)});
            g.FillPolygon(Brushes.White, new PointF[]{new PointF(177,177),new PointF(180,169),new PointF(184,172)});
            Diameter(g,220,120,"40",dim);
            g.DrawLine(fine,45,292,45,380);
            g.DrawLine(fine,261,292,261,380);
            g.DrawLine(dim,45,368,129,368);
            g.DrawLine(dim,177,368,261,368);
            g.FillPolygon(Brushes.White, new PointF[]{new PointF(45,368),new PointF(54,365.6f),new PointF(54,370.4f)});
            g.FillPolygon(Brushes.White, new PointF[]{new PointF(261,368),new PointF(252,365.6f),new PointF(252,370.4f)});
            Diameter(g,136,368,"120",dim);
        }
    }

    private sealed class ActionButton : Button
    {
        private readonly bool main;
        private readonly float scale;
        private bool hovered, pressed;
        public bool Arrow;
        internal ActionButton(bool main, float scale)
        {
            this.main = main;
            this.scale = scale;
            SetStyle(ControlStyles.UserPaint | ControlStyles.OptimizedDoubleBuffer |
                     ControlStyles.AllPaintingInWmPaint | ControlStyles.ResizeRedraw, true);
            FlatStyle = FlatStyle.Flat;
            FlatAppearance.BorderSize = 0;
            BackColor = Color.White;
            Cursor = Cursors.Hand;
        }
        protected override void OnMouseEnter(EventArgs e) { base.OnMouseEnter(e); hovered = true; Invalidate(); }
        protected override void OnMouseLeave(EventArgs e) { base.OnMouseLeave(e); hovered = pressed = false; Invalidate(); }
        protected override void OnMouseDown(MouseEventArgs e) { base.OnMouseDown(e); pressed = true; Invalidate(); }
        protected override void OnMouseUp(MouseEventArgs e) { base.OnMouseUp(e); pressed = false; Invalidate(); }
        protected override void OnPaint(PaintEventArgs e)
        {
            Graphics g = e.Graphics;
            g.Clear(Color.White);
            g.SmoothingMode = SmoothingMode.AntiAlias;
            g.TextRenderingHint = TextRenderingHint.AntiAliasGridFit;
            var rect = new RectangleF(.8f, .8f, Width-1.6f, Height-1.6f);
            Color bg = main ? (pressed ? Color.FromArgb(13,63,176) : hovered ? Color.FromArgb(15,77,199) : Blue)
                            : (pressed ? Mist : hovered ? Color.FromArgb(245,249,255) : Color.White);
            using (var path = Brand.Rounded(rect, 8*scale))
            using (var brush = new SolidBrush(bg))
            using (var line = new Pen(Color.FromArgb(203,215,232), scale))
            {
                g.FillPath(brush,path);
                if (!main) g.DrawPath(line,path);
            }
            Color fg = main ? Color.White : Ink;
            Type(g, Text, Chinese, 16f * scale, true, fg,
                new RectangleF(0, 0, Width, Height), StringAlignment.Center);
            if (Arrow)
            {
                float fx = Width - 29 * scale, fy = Height / 2f;
                using (var pen = new Pen(fg, 1.8f*scale))
                {
                    pen.StartCap = pen.EndCap = LineCap.Round;
                    pen.LineJoin = LineJoin.Round;
                    g.DrawLine(pen, fx - 8*scale, fy, fx + 6*scale, fy);
                    g.DrawLines(pen, new PointF[] { new PointF(fx, fy-6*scale),
                        new PointF(fx + 6*scale, fy), new PointF(fx,fy+6*scale) });
                }
            }
            if (Focused && ShowFocusCues)
            {
                float pad = 4f*scale;
                using (var path = Brand.Rounded(new RectangleF(pad,pad,Width-2*pad,Height-2*pad), 5*scale))
                using (var focus = new Pen(main ? Color.White : Blue, Math.Max(1f,scale)))
                {
                    focus.DashStyle = DashStyle.Dot;
                    g.DrawPath(focus,path);
                }
            }
        }
    }
}
