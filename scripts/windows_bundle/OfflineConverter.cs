using System;
using System.IO;
using ACadSharp;
using ACadSharp.IO;

// This worker runs once per private, staged drawing. It never opens a CAD session.
internal static class OfflineConverter {
    private static int errors;
    private static int warnings;
    internal static void UnsetJogAngle() { ++warnings; }
    private static void OnNotice(object sender, NotificationEventArgs e) {
        if (e.NotificationType == NotificationType.Error) ++errors;
        else if (e.NotificationType != NotificationType.None) ++warnings;
#if TRACE_CAD_TEST
        if (errors + warnings < 9) Console.Error.WriteLine("{0} {1}", e.NotificationType, e.Message);
#endif
    }
    private static int Main(string[] args) {
        if (args.Length != 1 || (args[0] != "read" && args[0] != "write")) return 2;
        bool reading = args[0] == "read";
        string input = reading ? "input.dwg" : "input.dxf";
        string output = reading ? "converted.dxf" : "converted.dwg";
        try {
            CadDocument doc;
            using (Stream stream = File.OpenRead(input)) {
                doc = reading
                    ? DwgReader.Read(stream, new DwgReaderConfiguration { Failsafe = false }, OnNotice)
                    : DxfReader.Read(stream, new DxfReaderConfiguration { Failsafe = false }, OnNotice);
            }
            if (doc == null || errors > 0) return 3;
            // Some DXF templates leave $DIMSTYLE pointing to a missing ISO-25
            // while all actual dimensions name an existing style. Only repair
            // the current creation default. Do not rewrite entity overrides.
            if (!doc.DimensionStyles.Contains(doc.Header.CurrentDimensionStyleName)) {
                if (!doc.DimensionStyles.Contains("Standard")) return 6;
                doc.Header.CurrentDimensionStyleName = "Standard";
            }
            doc.Header.Version = ACadVersion.AC1032;
            using (Stream stream = new FileStream(output, FileMode.CreateNew, FileAccess.Write)) {
                if (reading) {
                    DxfWriter.Write(stream, doc, false, new DxfWriterConfiguration {
                        WriteAllHeaderVariables = true, WriteXData = true,
                        WriteXRecords = true, UpdateDimensionsInBlocks = false,
                        UpdateDimensionsInModel = false
                    }, OnNotice);
                } else {
                    DwgWriter.Write(stream, doc, new DwgWriterConfiguration {
                        WriteXData = true, WriteXRecords = true,
                        UpdateDimensionsInBlocks = false, UpdateDimensionsInModel = false
                    }, OnNotice);
                }
            }
            if (errors > 0) return 4;
            Console.WriteLine("ACadSharp {0} {1}", args[0], warnings);
            return 0;
        } catch (Exception e) {
#if TRACE_CAD_TEST
            Console.Error.WriteLine(e.ToString());
#else
            Console.Error.WriteLine(e.GetType().Name);
#endif
            return 5;
        }
    }
}
