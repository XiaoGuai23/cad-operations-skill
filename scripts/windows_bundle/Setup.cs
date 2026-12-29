using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows.Forms;

[assembly: AssemblyTitle("CAD Skill Windows 离线整合包")]
[assembly: AssemblyProduct("CAD Skill")]
[assembly: System.Runtime.Versioning.TargetFramework(".NETFramework,Version=v4.8")]

internal static class Setup {
    static readonly Encoding Utf8 = new UTF8Encoding(false,true);
    static readonly Assembly Self = Assembly.GetExecutingAssembly();
    static string root, sandbox;
    static string Hex(byte[] bytes) {return BitConverter.ToString(bytes).Replace("-","").ToLowerInvariant();}
    static string Hash(Stream stream) {
        using (var h = SHA256.Create()) return Hex(h.ComputeHash(stream));
    }
    static void Require(bool ok,string message) { if (!ok) throw new InvalidDataException(message); }
    static void CheckUserFolder(string variable,string known) {
        string configured=Environment.GetEnvironmentVariable(variable);
        Require(!String.IsNullOrWhiteSpace(known) && !String.IsNullOrWhiteSpace(configured) &&
                String.Equals(configured.Replace('/','\\').TrimEnd('\\'),known.TrimEnd('\\'),StringComparison.OrdinalIgnoreCase),
                variable+" 与 Windows 当前用户目录不一致。请从当前用户的资源管理器重新启动安装包。");
    }
    static Stream Resource(string name, string digest) {
        Stream s=Self.GetManifestResourceStream(name);
        if (s==null || Hash(s)!=digest) {
            if (s!=null) s.Dispose();
            throw new InvalidDataException("安装包校验失败，请重新取得完整的安装文件。");
        }
        s.Position=0;
        return s;
    }
    static void CheckFolder(string path) {
        for (var d=new DirectoryInfo(path);d!=null;d=d.Parent) {
            if (d.Exists && (d.Attributes & FileAttributes.ReparsePoint)!=0)
                throw new IOException("安装目标含链接，已停止写入。\r\n"+d.FullName);
        }
    }
    static void EnsureDir(string path) {
        CheckFolder(path); Directory.CreateDirectory(path); CheckFolder(path);
    }
    static string ForIO(string path) {
        // AppContext alone does not lift MAX_PATH when long paths are disabled by Windows.
        string full=Path.GetFullPath(path);
        if(full.StartsWith(@"\\?\"))return full;
        if(full.StartsWith(@"\\"))return @"\\?\UNC\"+full.Substring(2);
        return @"\\?\"+full;
    }
    static string Target(string folder,string name) {
        Require(name.Length>0 && name.IndexOfAny(new char[]{'\\',':','\0','\r','\n'})<0 && !name.StartsWith("/"),"安装资源路径无效。");
        foreach (var part in name.Split('/')) {
            Require(part.Length>0 && part!="." && part!=".." && !part.EndsWith(".") && !part.EndsWith(" "),"安装资源文件名无效。");
        }
        string path=Path.GetFullPath(Path.Combine(folder,name.Replace('/','\\')));
        Require(path.StartsWith(folder+"\\",StringComparison.OrdinalIgnoreCase),"安装资源超出目标目录。");
        return path;
    }
    static Dictionary<string,string> ReadIndex() {
        var files=new Dictionary<string,string>(StringComparer.OrdinalIgnoreCase);
        using (var stream=Resource("index",BuildInfo.Index))
        using (var input=new StreamReader(stream,Utf8)) {
            string line;
            while ((line=input.ReadLine())!=null) {
                Require(line.Length>65 && line[64]==' ',"安装包文件清单异常。");
                files.Add(line.Substring(65),line.Substring(0,64));
            }
        }
        foreach (string required in new string[]{"install.py","probe.py","py/python.exe","skills.json","sw-bridge.exe",
                "launcher.exe","client_bindings.py","shortcut_bindings.py","path_diagnostics.py",
                "dwg/dwgwrite.exe","dwg/dwgread.exe","dwg/dwg2dxf.exe","dwg/dxf2dwg.exe",
                "acadsharp/cad-convert.exe","py/pkgs/cad_skill_core/cad_drivers/_sharp_bundle.py",
                "py/pkgs/cad_skill_core/cad_cn.py","py/pkgs/cad_skill_core/cad_drivers/_libredwg_bylayer.py",
                "skills/cad-operations/references/solidworks-mcp.md","skills/cad-operations/references/local-drawing.md"})
            Require(files.ContainsKey(required),"缺少安装组件 "+required);
        return files;
    }
    static bool CheckTree(string top,string here, Dictionary<string,string> files, ref int count) {
        foreach(string dir in Directory.EnumerateDirectories(here)) {
            if ((File.GetAttributes(dir) & FileAttributes.ReparsePoint)!=0 || !CheckTree(top,dir,files,ref count))return false;
        }
        foreach(string real in Directory.EnumerateFiles(here)) {
            string name=real.Substring(top.Length+1).Replace('\\','/');
            string expected;
            if (!files.TryGetValue(name,out expected) || (File.GetAttributes(real) & FileAttributes.ReparsePoint)!=0)return false;
            using (var f=File.OpenRead(real)) if (Hash(f)!=expected)return false;
            ++count;
        }
        return true;
    }
    static string Reusable(string versions,Dictionary<string,string> files) {
        string marker=Path.Combine(root,"active.txt");
        if (!File.Exists(marker) || (File.GetAttributes(marker) & FileAttributes.ReparsePoint)!=0 || new FileInfo(marker).Length>64) return null;
        string id=File.ReadAllText(marker,Utf8).Trim();
        if (!Regex.IsMatch(id,@"\Ar[0-9a-f]{12}\z"))return null;
        string v=Path.Combine(versions,id);
        if (!Directory.Exists(v))return null;
        CheckFolder(v);
        int n=0;
        string io=ForIO(v);
        return CheckTree(io,io,files,ref n) && n==files.Count?v:null;
    }
    static void Extract(Stream storage,string folder,Dictionary<string,string> files,Action<int,string> progress) {
        var created=new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        long bytes=0;
        int last=0;
        using(var archive=new ZipArchive(storage,ZipArchiveMode.Read,true,Utf8)) {
            Require(archive.Entries.Count==files.Count,"安装组件数量不符。");
            foreach(var entry in archive.Entries) {
                string name=entry.FullName;
                string expected;
                Require(files.TryGetValue(name,out expected) && created.Add(name),"安装包中出现未知组件。");
                string target=Target(folder,name);
                string dir=Path.GetDirectoryName(target);
                if (!Directory.Exists(dir)) EnsureDir(dir);
                using(var input=entry.Open())
                using(var hash=SHA256.Create())
                using(var output=new FileStream(target,FileMode.CreateNew,FileAccess.Write,FileShare.None))
                using(var sink=new CryptoStream(output,hash,CryptoStreamMode.Write)) {
                    input.CopyTo(sink); sink.FlushFinalBlock();
                    Require(output.Length==entry.Length && Hex(hash.Hash)==expected,"文件解压校验失败 "+name);
                }
                bytes+=entry.Length;
                int pos=9+(int)(bytes*55/BuildInfo.Bytes);
                if (pos!=last) {
                    progress(pos,pos<26?"正在展开绘图组件":(pos<56?"正在准备独立运行环境":"正在整理中文技能与使用说明"));
                    last=pos;
                }
            }
        }
        Require(bytes==BuildInfo.Bytes,"解压大小不符。");
    }
    static void SafeDiscard(string folder) {
        // Only a fresh failed, unactivated staging directory can be discarded.
        CheckFolder(folder);
        foreach(var dir in Directory.EnumerateDirectories(folder))SafeDiscard(dir);
        foreach(var file in Directory.EnumerateFiles(folder)) {
            if ((File.GetAttributes(file) & FileAttributes.ReparsePoint)!=0)throw new IOException("保留链接 "+file);
            File.Delete(file);
        }
        Directory.Delete(folder,false);
    }
    static string RunPython(string path,TextWriter log,Action<int,string> progress,ref bool needsRecovery,bool repair) {
        var psi=new ProcessStartInfo(Path.Combine(path,"py","python.exe"),"-I -B -X utf8 install.py"+(repair ? " --repair" : ""));
        psi.CreateNoWindow=true;
        psi.WorkingDirectory=path;
        psi.UseShellExecute=false;
        psi.RedirectStandardOutput=psi.RedirectStandardError=true;
        psi.StandardOutputEncoding=psi.StandardErrorEncoding=Encoding.UTF8;
        psi.EnvironmentVariables["CAD_SKILL_PARENT_PATH"]=Environment.GetEnvironmentVariable("PATH")??"";
        psi.EnvironmentVariables["CAD_SKILL_PARENT_EXT"]=Environment.GetEnvironmentVariable("PATHEXT")??"";
        psi.EnvironmentVariables["PATH"]=Environment.SystemDirectory+";"+Environment.GetFolderPath(Environment.SpecialFolder.Windows);
        psi.EnvironmentVariables["CAD_SKILL_SANDBOX"]=sandbox!=null?"1":"0";
        psi.EnvironmentVariables["PATHEXT"]=".EXE;.COM;.BAT;.CMD";
        psi.EnvironmentVariables["NoDefaultCurrentDirectoryInExePath"]="1";
        psi.EnvironmentVariables["ComSpec"]=Path.Combine(Environment.SystemDirectory,"cmd.exe");
        // __PYVENV_LAUNCHER__ overrides sys.executable even with -I.
        foreach (string key in Environment.GetEnvironmentVariables().Keys) {
            if (key.StartsWith("PYTHON",StringComparison.OrdinalIgnoreCase) ||
                key.StartsWith("CONDA_",StringComparison.OrdinalIgnoreCase) ||
                key.StartsWith("VIRTUAL_ENV",StringComparison.OrdinalIgnoreCase) ||
                key.Equals("__PYVENV_LAUNCHER__",StringComparison.OrdinalIgnoreCase))
                psi.EnvironmentVariables.Remove(key);
        }
        if (sandbox!=null) {
            string tmp=Path.Combine(sandbox,"tmp");
            EnsureDir(tmp);
            var vars=psi.EnvironmentVariables;
            vars["HOME"]=vars["USERPROFILE"]=sandbox;
            vars["LOCALAPPDATA"]=Path.Combine(sandbox,"LocalAppData");
            vars["APPDATA"]=Path.Combine(sandbox,"AppData");
            vars["CODEX_HOME"]=Path.Combine(sandbox,".codex");
            vars["TEMP"]=vars["TMP"]=vars["TMPDIR"]=tmp;
            vars["HOMEDRIVE"]=sandbox.Substring(0,2);
            vars["HOMEPATH"]=sandbox.Substring(2);
        }
        string result=null, error=null;
        using (var proc=new Process()) {
            proc.StartInfo=psi;
            proc.ErrorDataReceived+=delegate(object sender,DataReceivedEventArgs e) {
                if (e.Data!=null)lock(log)log.WriteLine(e.Data);
            };
            proc.Start();
            proc.BeginErrorReadLine();
            string line;
            while ((line=proc.StandardOutput.ReadLine())!=null) {
                lock(log)log.WriteLine(line);
                if (line.StartsWith("STEP ")) {
                    var split=line.Split(new char[]{' '},3);
                    int n;
                    if(split.Length==3 && Int32.TryParse(split[1],out n))progress(n,split[2]);
                } else if(line.StartsWith("HISTORY "))needsRecovery=true;
                else if(line=="ROLLED_BACK")needsRecovery=false;
                else if(line.StartsWith("RESULT "))result=line.Substring(7);
                else if(line.StartsWith("ERROR "))error=line.Substring(6);
            }
            proc.WaitForExit();
            if (proc.ExitCode!=0 || result==null) {
                throw new IOException(error??"独立环境启动失败，状态码 "+proc.ExitCode+"。");
            }
        }
        return result;
    }
    static string Install(Action<int,string> progress,bool repair) {
        Require(!root.Contains(";"),"安装路径中含有分号，无法建立独立的命令路径。");
        string gateName=@"Local\CADSkill.Offline.Installer";
        if(sandbox!=null) {
            using(var path=new MemoryStream(Utf8.GetBytes(sandbox.ToUpperInvariant())))
                gateName+=".Test."+Hash(path);
        }
        using(var gate=new Mutex(false,gateName)) {
            bool locked;
            try {locked=gate.WaitOne(0);}catch(AbandonedMutexException){locked=true;}
            if (!locked)throw new IOException("另一个安装窗口正在处理，请稍后重试。");
            try {
                progress(2,"正在核对安装包");
                string logs=Path.Combine(root,"logs"), versions=Path.Combine(root,"v");
                EnsureDir(logs);
                EnsureDir(versions);
                string token=Guid.NewGuid().ToString("N").Substring(0,12);
                string logPath=Path.Combine(logs,DateTime.Now.ToString("yyyyMMdd-HHmmss")+"-"+token+".log");
                using(var log=new StreamWriter(new FileStream(logPath,FileMode.CreateNew,FileAccess.Write,FileShare.Read),Utf8)) {
                    log.AutoFlush=true;
                    string stage=null;
                    bool canDiscard=false,needsRecovery=false;
                    try {
                        log.WriteLine("CAD Skill "+BuildInfo.Version+" "+BuildInfo.Payload);
                        var entries=ReadIndex();
                        using (var input=Resource("payload",BuildInfo.Payload)) {
                            progress(6,"正在比对已有组件");
                            stage=Reusable(versions,entries);
                            if(stage==null) {
                                var drive=new DriveInfo(Path.GetPathRoot(root));
                                if (drive.AvailableFreeSpace<BuildInfo.Bytes+64L*1024*1024)throw new IOException("磁盘空间不足，请清理后重试。");
                                stage=Path.Combine(versions,"r"+token);
                                Require(!Directory.Exists(stage),"临时目录发生冲突，请重试。");
                                EnsureDir(stage);
                                canDiscard=true;
                                Extract(input,ForIO(stage),entries,progress);
                            } else {log.WriteLine("REUSE "+Path.GetFileName(stage));}
                        }
                        log.WriteLine("VERSION "+Path.GetFileName(stage));
                        progress(66,"正在启动隔离环境");
                        string message=RunPython(stage,log,progress,ref needsRecovery,repair);
                        canDiscard=false;
                        progress(100,"安装完成");
                        return message;
                    } catch(Exception ex) {
                        log.WriteLine(ex.ToString());
                        if (canDiscard && !needsRecovery && stage!=null) {
                            try {
                                string active=Path.Combine(root,"active.txt");
                                if (!File.Exists(active) || File.ReadAllText(active).Trim()!=Path.GetFileName(stage))SafeDiscard(ForIO(stage));
                            } catch(Exception cleanup) {log.WriteLine(cleanup.ToString());}
                        }
                        throw new IOException(ex.Message+"\r\n日志    "+logPath,ex);
                    }
                }
            } finally {gate.ReleaseMutex();}
        }
    }
    [STAThread]
    public static int Main(string[] args) {
        // Keep path handling local to this process. Never change the Windows registry.
        AppContext.SetSwitch("Switch.System.IO.UseLegacyPathHandling",false);
        AppContext.SetSwitch("Switch.System.IO.BlockLongPaths",false);
        bool test=args.Length==2 && (args[0]=="--sandbox" || args[0]=="--sandbox-repair");
        try {
            if (args.Length>0 && !test)return 2;
            if (test) {
                sandbox=Path.GetFullPath(args[1]).TrimEnd('\\');
                CheckFolder(sandbox);
                Require(Regex.IsMatch(sandbox,@"\A[A-Za-z]:\\.+") && File.Exists(Path.Combine(sandbox,".cad-test")),
                        "测试必须使用预先标记的独立目录。");
                root=Path.Combine(sandbox,"LocalAppData","CAD-Skill");
                Install(delegate(int n,string s){},args[0]=="--sandbox-repair");
                return 0;
            }
            string local=Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            Require(!String.IsNullOrWhiteSpace(local),"当前用户没有可用的本地应用目录。");
            root=Path.Combine(local,"CAD-Skill");
            string profile=Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
            // Stop before even creating the log or staging directory. The Python
            // installer independently checks these known folders on restore.
            CheckUserFolder("USERPROFILE",profile);
            CheckUserFolder("LOCALAPPDATA",local);
            string codex=Environment.GetEnvironmentVariable("CODEX_HOME");
            if (String.IsNullOrWhiteSpace(codex))codex=Path.Combine(profile,".codex");
            Require(Regex.IsMatch(codex,@"\A[A-Za-z]:[\\/]") && !codex.Contains(".."+Path.DirectorySeparatorChar)
                && !codex.Contains("../"),"请将 CODEX_HOME 设为本地绝对目录。");
            bool upgrade=File.Exists(Path.Combine(root,"active.txt")) ||
                File.Exists(Path.Combine(codex,@"skills\cad-operations\SKILL.md")) ||
                File.Exists(Path.Combine(profile,@".agents\skills\cad-operations\SKILL.md"));
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            Application.Run(new InstallerWindow(BuildInfo.Version,upgrade,(int)((BuildInfo.Bytes+1048575)/1048576)+64,Install,root));
            return 0;
        } catch(Exception ex) {
            if (!test)MessageBox.Show(ex.Message,"CAD Skill",MessageBoxButtons.OK,MessageBoxIcon.Error);
            return 1;
        }
    }
}
