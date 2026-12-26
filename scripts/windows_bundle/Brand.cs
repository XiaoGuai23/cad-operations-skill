using System;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.IO;

// Shared CAD Skill symbol, generated from geometry at every icon size.
// Compiling this file by itself only requires System.Drawing.
public static class Brand
{
    internal static GraphicsPath Rounded(RectangleF r, float radius)
    {
        var path = new GraphicsPath();
        float d = Math.Min(2f * radius, Math.Min(r.Width, r.Height));
        if (d <= 0f) { path.AddRectangle(r); return path; }
        path.AddArc(r.Left, r.Top, d, d, 180, 90);
        path.AddArc(r.Right - d, r.Top, d, d, 270, 90);
        path.AddArc(r.Right - d, r.Bottom - d, d, d, 0, 90);
        path.AddArc(r.Left, r.Bottom - d, d, d, 90, 90);
        path.CloseFigure();
        return path;
    }

    private static PointF[] Polygon(params float[] coords)
    {
        PointF[] p = new PointF[coords.Length / 2];
        for (int i = 0; i < p.Length; ++i)
            p[i] = new PointF(coords[2*i], coords[2*i + 1]);
        return p;
    }

    // A machined hexagonal bush in axonometric projection.
    internal static void Symbol(Graphics g, RectangleF bounds, bool tile)
    {
        GraphicsState gs = g.Save();
        g.SmoothingMode = SmoothingMode.AntiAlias;
        g.TranslateTransform(bounds.X, bounds.Y);
        g.ScaleTransform(bounds.Width / 100f, bounds.Height / 100f);
        if (tile)
        {
            using (var frame = Rounded(new RectangleF(2, 2, 96, 96), 22))
            using (var fill = new LinearGradientBrush(new PointF(15, 2), new PointF(80, 98),
                Color.FromArgb(31, 115, 248), Color.FromArgb(8, 47, 151)))
                g.FillPath(fill, frame);
            g.TranslateTransform(5f, 5f);
            g.ScaleTransform(.90f, .90f);
        }
        using (var left = new SolidBrush(Color.FromArgb(132, 225, 253)))
        using (var right = new SolidBrush(Color.FromArgb(66, 169, 242)))
        using (var wall = new SolidBrush(Color.FromArgb(24, 73, 166)))
        using (var inner = new SolidBrush(Color.FromArgb(46, 127, 228)))
        {
            g.FillPolygon(right, Polygon(10, 26, 90, 26, 90, 70, 50, 93, 10, 70));
            g.FillPolygon(left, Polygon(10, 27, 50, 48, 50, 93, 10, 70));
            g.FillPolygon(Brushes.White, Polygon(50, 5, 90, 26, 90, 50, 50, 71, 10, 50, 10, 26));
            g.FillEllipse(wall, 28, 24, 44, 28);
            g.SetClip(new RectangleF(26, 20, 48, 35));
            using (var hole = new GraphicsPath())
            {
                hole.AddEllipse(28, 24, 44, 28);
                g.SetClip(hole, CombineMode.Intersect);
                g.FillEllipse(inner, 28, 34, 44, 28);
            }
        }
        g.Restore(gs);
    }

    private static byte[] Frame(int n)
    {
        int render = n <= 64 ? 4 * n : 2 * n;
        using (var source = new Bitmap(render, render, PixelFormat.Format32bppArgb))
        using (var icon = new Bitmap(n, n, PixelFormat.Format32bppArgb))
        using (var data = new MemoryStream())
        {
            using (var g = Graphics.FromImage(source))
                Symbol(g, new RectangleF(0, 0, render, render), true);
            using (var g = Graphics.FromImage(icon))
            {
                g.CompositingMode = CompositingMode.SourceCopy;
                g.InterpolationMode = InterpolationMode.HighQualityBicubic;
                g.PixelOffsetMode = PixelOffsetMode.HighQuality;
                g.DrawImage(source, new Rectangle(0, 0, n, n), 0, 0, render, render, GraphicsUnit.Pixel);
            }
            if (n == 256)
            {
                icon.Save(data, ImageFormat.Png);
                return data.ToArray();
            }
            // BGRA + a mono transparency mask, with DIB rows padded to DWORDs.
            using (var writer = new BinaryWriter(data))
            {
                int stride = (n + 31) / 32 * 4;
                byte[] mask = new byte[stride * n];
                writer.Write(40);
                writer.Write(n);
                writer.Write(2 * n);
                writer.Write((ushort)1);
                writer.Write((ushort)32);
                writer.Write(0);
                writer.Write(4 * n * n);
                writer.Write(0); writer.Write(0); writer.Write(0); writer.Write(0);
                for (int row = 0; row < n; ++row)
                    for (int x = 0; x < n; ++x)
                    {
                        Color c = icon.GetPixel(x, n - row - 1);
                        writer.Write(c.ToArgb());
                        if (c.A == 0) mask[row * stride + x / 8] |= (byte)(0x80 >> (x % 8));
                    }
                writer.Write(mask);
                writer.Flush();
                return data.ToArray();
            }
        }
    }

    private static void WriteIcon(Stream output, int[] sizes)
    {
        byte[][] frames = Array.ConvertAll(sizes, new Converter<int, byte[]>(Frame));
        var writer = new BinaryWriter(output);
        writer.Write((ushort)0);
        writer.Write((ushort)1);
        writer.Write((ushort)sizes.Length);
        int offset = 6 + 16 * sizes.Length;
        for (int i = 0; i < sizes.Length; ++i)
        {
            byte side = (byte)(sizes[i] == 256 ? 0 : sizes[i]);
            writer.Write(side);
            writer.Write(side);
            writer.Write((ushort)0);
            writer.Write((ushort)1);
            writer.Write((ushort)32);
            writer.Write(frames[i].Length);
            writer.Write(offset);
            offset += frames[i].Length;
        }
        foreach (byte[] data in frames) writer.Write(data);
        writer.Flush();
    }

    public static void SaveIcon(string path)
    {
        using (var file = new FileStream(path, FileMode.Create, FileAccess.Write, FileShare.None))
            WriteIcon(file, new int[] { 16, 20, 24, 32, 40, 48, 64, 96, 128, 256 });
    }

    internal static Icon WindowIcon()
    {
        using (var data = new MemoryStream())
        {
            WriteIcon(data, new int[] { 16, 20, 24, 32, 40, 48 });
            data.Position = 0;
            using (var icon = new Icon(data, 32, 32))
                return (Icon)icon.Clone();
        }
    }
}
