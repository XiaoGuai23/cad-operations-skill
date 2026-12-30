// Test-only launcher. No Setup, skill registration, PATH writes or installed CAD runtime lookup.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;

internal static class SwProbeLauncher {
    static void Ordinary(string path) {
        if ((File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0)
            throw new IOException("Reparse point");
    }

    static void VerifyFiles(string root, string dir, Dictionary<string,string> hashes) {
        Ordinary(dir);
        foreach (string path in Directory.EnumerateFileSystemEntries(dir)) {
            Ordinary(path);
            if (Directory.Exists(path)) {
                VerifyFiles(root, path, hashes);
                continue;
            }
            string name=path.Substring(root.Length+1).Replace('\\','/'), expected;
            if (!hashes.TryGetValue(name, out expected)) throw new IOException("Unexpected file");
            using (var stream=File.OpenRead(path))
            using (var sha=SHA256.Create()) {
                string digest=BitConverter.ToString(sha.ComputeHash(stream)).Replace("-","").ToLowerInvariant();
                if (digest!=expected) throw new IOException("File mismatch");
            }
            hashes.Remove(name);
        }
    }

    static void Verify(string runtime) {
        var hashes=new Dictionary<string,string>(StringComparer.OrdinalIgnoreCase);
        using (var reader=new StreamReader(Assembly.GetExecutingAssembly().GetManifestResourceStream("index"),Encoding.UTF8)) {
            string line;
            while ((line=reader.ReadLine())!=null) hashes.Add(line.Substring(65),line.Substring(0,64));
        }
        if (!hashes.ContainsKey("py/python.exe") || !hashes.ContainsKey("sw-bridge.exe") ||
            !hashes.ContainsKey("sw_probe.py") || !hashes.ContainsKey("probe.json"))
            throw new IOException("Invalid index");
        VerifyFiles(runtime,runtime,hashes);
        if (hashes.Count!=0) throw new IOException("Incomplete runtime");
    }

    static int Run(string runtime, string folder, bool offline) {
        string py=Path.Combine(runtime,"py"), tmp=Path.Combine(folder,"cache");
        Directory.CreateDirectory(tmp);
        Ordinary(tmp);
        var psi=new ProcessStartInfo(Path.Combine(py,"python.exe"),
            "-I -B -X utf8 \""+Path.Combine(runtime,"sw_probe.py")+"\" "+(offline?"--self-check":"--run"));
        psi.WorkingDirectory=folder;
        psi.UseShellExecute=false;
        var vars=psi.EnvironmentVariables;
        // A clean child environment also excludes __PYVENV_LAUNCHER__, which overrides -I.
        vars.Clear();
        foreach (var key in new[]{"OS","SystemDrive","PROCESSOR_ARCHITECTURE","PROCESSOR_IDENTIFIER","NUMBER_OF_PROCESSORS"}) {
            string value=Environment.GetEnvironmentVariable(key);
            if (!String.IsNullOrEmpty(value)) vars[key]=value;
        }
        string windows=Environment.GetFolderPath(Environment.SpecialFolder.Windows);
        string system=Environment.SystemDirectory;
        vars["SystemRoot"]=vars["WINDIR"]=windows;
        vars["PATH"]=py+";"+system+";"+windows;
        vars["PATHEXT"]=".EXE;.COM;.BAT;.CMD";
        vars["ComSpec"]=Path.Combine(system,"cmd.exe");
        vars["NoDefaultCurrentDirectoryInExePath"]="1";
        foreach (var key in new[]{"TMP","TEMP","TMPDIR","HOME","USERPROFILE","APPDATA","LOCALAPPDATA","MPLCONFIGDIR","XDG_CACHE_HOME"})
            vars[key]=tmp;
        vars["MPLBACKEND"]="Agg";
        using (var child=Process.Start(psi)) {
            // Do not time out or kill an active SOLIDWORKS edit.
            child.WaitForExit();
            return child.ExitCode;
        }
    }

    public static int Main(string[] args) {
        bool offline=args.Length==1 && args[0]=="--self-check";
        if (args.Length>0 && !offline) return 2;
        Console.OutputEncoding=new UTF8Encoding(false);
        string folder=null, phase="integrity";
        int code=1;
        try {
            string root=Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location);
            string runtime=Path.Combine(root,"runtime");
            if (root.Contains(";") || root.StartsWith(@"\\") ||
                new DriveInfo(Path.GetPathRoot(root)).DriveType==DriveType.Network)
                throw new IOException("Local folder required");
            for (var dir=new DirectoryInfo(root);dir!=null;dir=dir.Parent) Ordinary(dir.FullName);
            string runs=Path.Combine(root,"runs");
            Directory.CreateDirectory(runs);
            Ordinary(runs);
            string next=Path.Combine(runs,Guid.NewGuid().ToString("N"));
            Directory.CreateDirectory(next);
            Ordinary(next);
            folder=next;
            Console.WriteLine("CAD Skill {0} · SOLIDWORKS 2026 法兰实测工具",ProbeBuild.Version);
            Console.WriteLine("正在核对独立运行文件。无需安装，所有结果保留在本地。");
            Verify(runtime);
            phase="runtime";
            if (offline) Console.WriteLine("离线自检不会连接 CAD。");
            else {
                if (!ProbeBuild.Release) throw new InvalidOperationException("Self-check only");
                Console.WriteLine("请先保存已有工作，打开 SOLIDWORKS 2026 经典桌面版。优先使用没有其他文档的会话。");
                Console.WriteLine("同意后只对新法兰试改厚度和孔径，重建并恢复。请勿切换文档。");
            }
            code=Run(runtime,folder,offline);
            if (!File.Exists(Path.Combine(folder,"feedback.json"))) throw new IOException("No test result");
            if (code==0)
                Console.WriteLine(offline?"离线自检通过。尚未进行实机验收。":"法兰实机验收通过。已回读零件并核对试改与恢复结果。");
            else if (code==3) Console.WriteLine("已取消，未连接 SOLIDWORKS。");
            else if (code==4) Console.WriteLine("未连接到合适的会话。请确认 SOLIDWORKS 2026 已手动打开，且使用相同用户和权限。");
            else Console.WriteLine("未通过实机或运行环境检查。请保留本地报告，勿将零件用于正式交付。");
        } catch (Exception) {
            code=1;
            Console.WriteLine("启动失败。请从可信来源重新核对压缩包，完整解压到可写的本地短路径。");
            if (folder!=null) {
                try {
                    using (var stream=new FileStream(Path.Combine(folder,"feedback.json"),FileMode.CreateNew,FileAccess.Write))
                    using (var writer=new StreamWriter(stream,new UTF8Encoding(false)))
                        writer.Write("{\"test\":\"SW2026-flange\",\"commit\":\""+ProbeBuild.Commit+
                            "\",\"status\":\"failed\",\"stage\":\""+phase+"\"}");
                } catch (IOException) { }
                catch (UnauthorizedAccessException) { }
            }
        }
        if (folder!=null && File.Exists(Path.Combine(folder,"feedback.json"))) {
            Console.WriteLine("结果目录  "+folder);
            Console.WriteLine("反馈时仅发送 feedback.json。完整报告可能包含本机路径。");
        }
        if (!offline && !Console.IsInputRedirected && !Console.IsOutputRedirected) {
            Console.WriteLine("按回车键关闭。");
            Console.ReadLine();
        }
        return code;
    }
}
