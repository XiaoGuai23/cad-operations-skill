using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Web.Script.Serialization;
[assembly: AssemblyTitle("CAD Skill")]
[assembly: AssemblyProduct("CAD Skill for Windows")]
[assembly: System.Runtime.Versioning.TargetFramework(".NETFramework,Version=v4.8")]
internal static class StartCadSkill {
    static void Require(bool ok) {
        if (!ok) throw new InvalidDataException("启动器、版本记录或私有运行目录不一致。请重新运行当前整合包修复。");
    }
    static string Digest(string path) {
        using (var f = File.OpenRead(path))
        using (var h = SHA256.Create())
            return BitConverter.ToString(h.ComputeHash(f)).Replace("-", "").ToLowerInvariant();
    }
    static string Ordinary(string root, string rel) {
        string part = root;
        foreach (string name in rel.Split('/')) {
            part = Path.Combine(part, name);
            Require((File.GetAttributes(part) & FileAttributes.ReparsePoint) == 0);
        }
        return part;
    }
    static string CheckedRuntime(string file, string root) {
        // Every entry point uses the same committed release. Never try an older
        // v/ folder or a PATH interpreter if a switch is incomplete.
        Require((File.GetAttributes(root) & FileAttributes.ReparsePoint) == 0);
        string marker = Ordinary(root, "active.txt");
        Require(new FileInfo(marker).Length <= 64);
        string active = File.ReadAllText(marker).Trim();
        Require(Regex.IsMatch(active, @"\Ar[0-9a-f]{12}\z"));
        string record = Ordinary(root, ".cad-skill-state.json");
        Require(new FileInfo(record).Length <= 65536);
        var state = new JavaScriptSerializer().Deserialize<Dictionary<string,object>>(File.ReadAllText(record));
        var self = Assembly.GetExecutingAssembly();
        string version = self.GetName().Version.ToString(3);
        Require(state != null && (string)state["product"] == "CAD-Skill.Windows.v2" &&
            (string)state["active"] == active && (string)state["version"] == version &&
            (string)state["bundle_id"] == "CAD-Skill-" + version + "-Win64");
        var files = new Dictionary<string,object>((Dictionary<string,object>)state["files"],StringComparer.OrdinalIgnoreCase);
        Require((string)files[Path.GetFileName(file)] == Digest(Ordinary(root,Path.GetFileName(file))));
        string dir = Ordinary(root,"v/" + active);
        // Build-time identities only cover the bootstrap files. The converter
        // router independently verifies each engine and can tolerate loss of one.
        Require(RuntimeIdentity.Files.Length > 0);
        foreach (string entry in RuntimeIdentity.Files) {
            string path = Ordinary(dir,entry.Substring(65));
            Require(Digest(path) == entry.Substring(0,64));
        }
        return dir;
    }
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
        bool info = false;
        try {
            AppContext.SetSwitch("Switch.System.IO.UseLegacyPathHandling",false);
            AppContext.SetSwitch("Switch.System.IO.BlockLongPaths",false);
            string file = Assembly.GetExecutingAssembly().Location;
            string kind = Path.GetFileNameWithoutExtension(file).ToLowerInvariant();
            string root = Path.GetDirectoryName(file);
            bool runtimeOnly = kind == "cad-skill" && (args.Length == 1 ||
                (args.Length == 2 && args[1] == "--json")) && args[0] == "--runtime-info";
            info = runtimeOnly || (kind == "cad-skill" && ((args.Length == 1 &&
                (args[0] == "--bundle-info" || args[0] == "--doctor")) ||
                (args.Length == 2 && args[0] == "--doctor" && args[1] == "--json")));
            string dir = CheckedRuntime(file,root);
            string python = Path.Combine(dir,"py");
            string bin = Path.Combine(python,"python.exe");
            string tool = Path.Combine(dir,"dwg");
            // One broken converter must not prevent diagnostics or the other engine.
            if (!File.Exists(bin) || !File.Exists(Path.Combine(python, "python312._pth")))
                throw new FileNotFoundException("私有 Python 不完整，请重新运行整合包修复。");
            bool shell = kind == "cad shell";
            List<string> cmd = new List<string>(new string[]{"-I","-B","-X","utf8"});
            switch(kind) {
                case "cad-skill":
                    if (info) {
                        cmd.Add(Path.Combine(dir,"install.py"));
                        args = new string[]{runtimeOnly ? "--runtime-info" : "--info"};
                    } else {
                        cmd.Add("-m");
                        cmd.Add("cad_skill_core");
                    }
                    break;
                case "cad-cn": cmd.Add("-m");cmd.Add("cad_skill_core.cad_cn");break;
                case "python-cad": break;
                case "cad studio": cmd.Add(Path.Combine(dir,"studio.py"));break;
                case "cad solidworks": cmd.Add(Path.Combine(dir,"studio.py"));cmd.Add("--solidworks");break;
                case "cad shell":
                    if (args.Length != 0 && !(args.Length == 1 && args[0] == "--check"))
                        throw new ArgumentException("CAD Shell.exe 仅接受 --check 参数。");
                    break;
                default: throw new InvalidDataException("请保留程序原名。");
            }
            cmd.AddRange(args);
            ProcessStartInfo psi = new ProcessStartInfo(bin, String.Join(" ",cmd.ConvertAll(Arg).ToArray()));
            psi.UseShellExecute = false;
            string system = Environment.SystemDirectory;
            string windows = Environment.GetFolderPath(Environment.SpecialFolder.Windows);
            if (root.Contains(";") || dir.Contains(";"))
                throw new InvalidDataException("安装路径中含有分号，无法建立独立的命令路径。");
            // The child, including scripts it invokes, always resolves the same private
            // programs. Leave the parent terminal, other Python installations and registry alone.
            psi.EnvironmentVariables["PATH"] = String.Join(";",new string[]{python,tool,root,system,windows});
            psi.EnvironmentVariables["PATHEXT"] = ".EXE;.COM;.BAT;.CMD";
            psi.EnvironmentVariables["NoDefaultCurrentDirectoryInExePath"] = "1";
            psi.EnvironmentVariables["ComSpec"] = Path.Combine(system,"cmd.exe");
            if (shell) {
                psi.FileName = Path.Combine(system,"cmd.exe");
                psi.WorkingDirectory = root;
                psi.Arguments = args.Length == 1
                    ? "/d /c cad-skill --version && python --version && cad-cn --help"
                    : "/d /k title CAD Skill && cad-skill --version && python --version";
            }
            psi.EnvironmentVariables.Remove("CAD_SKILL_PARENT_PATH");
            psi.EnvironmentVariables.Remove("CAD_SKILL_PARENT_EXT");
            psi.EnvironmentVariables.Remove("CAD_SKILL_SANDBOX");
            if (info && !runtimeOnly) {
                psi.EnvironmentVariables["CAD_SKILL_PARENT_PATH"] = Environment.GetEnvironmentVariable("PATH") ?? "";
                psi.EnvironmentVariables["CAD_SKILL_PARENT_EXT"] = Environment.GetEnvironmentVariable("PATHEXT") ?? "";
            }
            psi.EnvironmentVariables["LIBREDWG_BIN_DIR"] = tool;
            psi.EnvironmentVariables["CAD_DISABLE_USER_TOOLS"] = "1";
            psi.EnvironmentVariables["MPLCONFIGDIR"] = Path.Combine(root,"cache","matplotlib");
            psi.EnvironmentVariables["XDG_CACHE_HOME"] = Path.Combine(root,"cache");
            psi.EnvironmentVariables["XDG_CONFIG_HOME"] = Path.Combine(root,"cache","cfg");
            foreach (string key in Environment.GetEnvironmentVariables().Keys) {
                if (key.StartsWith("PYTHON",StringComparison.OrdinalIgnoreCase) ||
                    key.StartsWith("CONDA_",StringComparison.OrdinalIgnoreCase) ||
                    key.StartsWith("VIRTUAL_ENV",StringComparison.OrdinalIgnoreCase) ||
                    key.Equals("__PYVENV_LAUNCHER__",StringComparison.OrdinalIgnoreCase))
                    psi.EnvironmentVariables.Remove(key);
            }
            psi.EnvironmentVariables["PYTHONNOUSERSITE"] = "1";
            using (Process child = Process.Start(psi)) {
                child.WaitForExit();
                if (child.ExitCode != 0 && (kind == "cad studio" || kind == "cad solidworks") && !Console.IsInputRedirected) {
                    Console.WriteLine("工作台未正常启动，按回车键关闭窗口。");
                    Console.ReadLine();
                }
                return child.ExitCode;
            }
        } catch (Exception ex) {
            if (info)
                Console.WriteLine("{\"status\":\"error\",\"error\":\"BUNDLE_STARTUP_FAILED\",\"native_desktop_checked\":false}");
            Console.Error.WriteLine("CAD Skill  " + ex.Message);
            return 1;
        }
    }
}
