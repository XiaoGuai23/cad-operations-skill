using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Text;
using System.Text.RegularExpressions;
[assembly: AssemblyTitle("CAD Skill")]
[assembly: AssemblyProduct("CAD Skill for Windows")]
[assembly: System.Runtime.Versioning.TargetFramework(".NETFramework,Version=v4.8")]
internal static class StartCadSkill {
    // Quote following CommandLineToArgvW rules, including a final backslash.
    static string Arg(string s) {
        StringBuilder b = new StringBuilder("\"");
        int n = 0;
        foreach (char c in s) {
            if (c == '\\') { ++n; continue; }
            if (c == '"') b.Append('\\', n + 1);
            b.Append('\\', n).Append(c); n = 0;
        }
        return b.Append('\\', 2*n).Append('"').ToString();
    }
    static int Main(string[] args) {
        try {
            string file = Assembly.GetExecutingAssembly().Location;
            string kind = Path.GetFileNameWithoutExtension(file).ToLowerInvariant();
            string root = Path.GetDirectoryName(file);
            string active = File.ReadAllText(Path.Combine(root, "active.txt")).Trim();
            if (!Regex.IsMatch(active, @"^r[0-9a-f]{12}$")) throw new InvalidDataException("安装记录不完整，请重新运行整合包。");
            string dir = Path.Combine(root, "v", active);
            string bin = Path.Combine(dir,"py","python.exe");
            string tool = Path.Combine(dir,"dwg");
            if (!File.Exists(bin) || !File.Exists(Path.Combine(tool,"dxf2dwg.exe")) || !File.Exists(Path.Combine(tool,"dwg2dxf.exe")))
                throw new FileNotFoundException("组件不完整，请重新运行整合包修复。");
            List<string> cmd = new List<string>(new string[]{"-I","-B","-X","utf8"});
            switch(kind) {
                case "cad-skill":
                    if (args.Length == 1 && args[0] == "--bundle-info") {
                        cmd.Add(Path.Combine(dir,"install.py"));
                        args = new string[]{"--info"};
                    } else {
                        cmd.Add("-m");
                        cmd.Add("cad_skill_core");
                    }
                    break;
                case "cad-cn": cmd.Add("-m");cmd.Add("cad_skill_core.cad_cn");break;
                case "python-cad": break;
                case "cad studio": cmd.Add(Path.Combine(dir,"studio.py"));break;
                case "cad solidworks": cmd.Add(Path.Combine(dir,"studio.py"));cmd.Add("--solidworks");break;
                default: throw new InvalidDataException("请保留程序原名。");
            }
            cmd.AddRange(args);
            ProcessStartInfo psi = new ProcessStartInfo(bin, String.Join(" ",cmd.ConvertAll(Arg).ToArray()));
            psi.UseShellExecute = false;
            psi.EnvironmentVariables["LIBREDWG_BIN_DIR"] = tool;
            psi.EnvironmentVariables["CAD_DISABLE_USER_TOOLS"] = "1";
            psi.EnvironmentVariables["MPLCONFIGDIR"] = Path.Combine(root,"cache","matplotlib");
            psi.EnvironmentVariables["XDG_CACHE_HOME"] = Path.Combine(root,"cache");
            psi.EnvironmentVariables["XDG_CONFIG_HOME"] = Path.Combine(root,"cache","cfg");
            psi.EnvironmentVariables.Remove("PYTHONHOME");
            psi.EnvironmentVariables.Remove("PYTHONPATH");
            using (Process child = Process.Start(psi)) {
                child.WaitForExit();
                if (child.ExitCode != 0 && (kind == "cad studio" || kind == "cad solidworks") && !Console.IsInputRedirected) {
                    Console.WriteLine("工作台未正常启动，按回车键关闭窗口。");
                    Console.ReadLine();
                }
                return child.ExitCode;
            }
        } catch (Exception ex) {Console.Error.WriteLine("CAD Skill  " + ex.Message);return 1;}
    }
}
