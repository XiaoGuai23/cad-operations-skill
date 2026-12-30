// .NET Framework 4.8, x64, C# 5. No interop assemblies or macros required.
// Only the explicit CLI entry point attaches to an existing classic desktop session.
using System;
using System.IO;
using System.Text;
using System.Linq;
using System.Globalization;
using System.Collections.Generic;
using System.Dynamic;
using System.Reflection;
using System.Runtime.ExceptionServices;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.ComTypes;
using System.Text.RegularExpressions;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using J = System.Collections.Generic.Dictionary<string, object>;
using CT = System.Runtime.InteropServices.ComTypes;

namespace CadSkill.Native
{
    internal sealed class BridgeError : Exception {
        internal readonly string Status;
        internal BridgeError(string message, string status = "failed") : base(message) { Status = status; }
    }

    // Keep the CLR dynamic binder away from the RCW. Some SOLIDWORKS installations
    // expose IDispatch but fail the binder's type-info lookup (TYPE_E_ELEMENTNOTFOUND).
    // Use the CLR's Automation marshaller so VARIANTs, BSTRs and EXCEPINFO stay owned
    // by the runtime even when Invoke fails. Only by-ref arguments need a modifier.
    internal interface IRefValue {
        object Boxed { get; set; }
    }
    internal abstract class RefValue<T> : IRefValue where T:struct {
        internal T Value;
        protected RefValue(T value) { Value=value; }
        object IRefValue.Boxed {
            get { return Value; }
            set {
                if(!(value is T)) throw new BridgeError("SOLIDWORKS 返回的引用参数类型不符。");
                Value=(T)value;
            }
        }
    }
    internal sealed class RefBool : RefValue<bool> { internal RefBool(bool value):base(value) {} }
    internal sealed class RefInt : RefValue<int> { internal RefInt(int value):base(value) {} }
    internal sealed class RefDouble : RefValue<double> { internal RefDouble(double value):base(value) {} }
    internal sealed class DispatchNull {}
    internal sealed class ComProxy : DynamicObject {
        readonly object target;
        ComProxy(object value) { target=value; }
        internal static object Wrap(object value) {
            if(value==null || value is ComProxy) return value;
            if(Marshal.IsComObject(value)) return new ComProxy(value);
            Array array=value as Array;
            if(array!=null && array.Rank==1 && !array.GetType().GetElementType().IsValueType && !(array is string[]))
                return array.Cast<object>().Select(Wrap).ToArray();
            return value;
        }
        internal static object Unwrap(object value) {
            ComProxy proxy=value as ComProxy;
            if(proxy!=null) return proxy.target;
            object[] values=value as object[];
            if(values==null || value is string[] || value is DispatchWrapper[]) return value;
            object[] raw=values.Select(Unwrap).ToArray();
            // A relation's entity list needs SAFEARRAY(IDispatch), not
            // SAFEARRAY(VARIANT). Leave mixed arrays and coordinates alone.
            if(raw.Length>0 && raw.All(v=>v!=null && Marshal.IsComObject(v)))
                return raw.Select(v=>new DispatchWrapper(v)).ToArray();
            return raw;
        }
        static object Invoke(object raw,string name,BindingFlags flags,object[] args,ParameterModifier[] modifiers=null) {
            try {
                return Wrap(raw.GetType().InvokeMember(name,flags,null,raw,args,modifiers,null,null));
            } catch(TargetInvocationException ex) {
                if(ex.InnerException!=null) ExceptionDispatchInfo.Capture(ex.InnerException).Throw();
                throw;
            }
        }
        internal static object InvokeTyped(object value,string name,params object[] args) {
            object raw=Unwrap(value);
            object[] actual=new object[args.Length];
            ParameterModifier[] modifiers=null;
            for(int i=0;i<args.Length;i++) {
                IRefValue output=args[i] as IRefValue;
                if(output!=null) {
                    if(modifiers==null) modifiers=new[]{new ParameterModifier(args.Length)};
                    modifiers[0][i]=true;
                    actual[i]=output.Boxed;
                } else if(args[i] is DispatchNull) {
                    actual[i]=Marshal.IsComObject(raw)?new DispatchWrapper(null):null;
                } else actual[i]=Unwrap(args[i]);
            }
            object result=Invoke(raw,name,BindingFlags.InvokeMethod,actual,modifiers);
            if(modifiers!=null)
                for(int i=0;i<args.Length;i++)
                    if(modifiers[0][i]) ((IRefValue)args[i]).Boxed=actual[i];
            return result;
        }
        internal static bool Missing(COMException ex) {
            return ex.ErrorCode==unchecked((int)0x80020003) || ex.ErrorCode==unchecked((int)0x80020006);
        }
        public override bool TryGetMember(GetMemberBinder binder,out object result) {
            try { result=Invoke(target,binder.Name,BindingFlags.GetProperty,new object[0]); }
            catch(COMException ex) {
                if(!Missing(ex)) throw;
                result=Invoke(target,binder.Name,BindingFlags.InvokeMethod,new object[0]);
            }
            return true;
        }
        public override bool TrySetMember(SetMemberBinder binder,object value) {
            Invoke(target,binder.Name,BindingFlags.SetProperty,new[]{Unwrap(value)});
            return true;
        }
        public override bool TryInvokeMember(InvokeMemberBinder binder,object[] args,out object result) {
            try { result=Invoke(target,binder.Name,BindingFlags.InvokeMethod,args.Select(Unwrap).ToArray()); }
            catch(COMException ex) {
                if(args.Length!=0 || !Missing(ex)) throw;
                result=Invoke(target,binder.Name,BindingFlags.GetProperty,new object[0]);
            }
            return true;
        }
        internal static bool BoolValue(object value) {
            if(value is bool) return (bool)value;
            if(value is short || value is int) {
                int number=Convert.ToInt32(value,CultureInfo.InvariantCulture);
                if(number==0 || number==1 || number==-1) return number!=0;
            }
            throw new BridgeError("SOLIDWORKS 返回了无效的布尔状态。");
        }
    }

    internal sealed class Plan {
        internal string Name, SourceSha256;
        internal double Volume;
        internal double[] Bounds;
        internal readonly List<Step> Steps = new List<Step>();
        internal static void Require(bool ok, string message) { if (!ok) throw new BridgeError(message); }
        static J Fields(object item, string names) {
            J obj = item as J;
            var keys = names.Split(' ');
            Require(obj != null && obj.Count == keys.Length && keys.All(k => obj.ContainsKey(k)), "原生建模计划字段不完整或含额外字段。");
            return obj;
        }
        static object[] Items(object obj, int min, int max) {
            var list = obj as object[];
            Require(list != null && list.Length >= min && list.Length <= max, "原生建模计划的数组长度有误。");
            return list;
        }
        static string Str(J obj, string k) {
            string s = obj[k] as string;
            Require(s != null, "字段 " + k + " 必须为文本。");
            return s;
        }
        static string Label(J obj) {
            string s = Str(obj, "name");
            Require(Regex.IsMatch(s, @"\A[a-zA-Z0-9\u3400-\u9fff _.-]{1,36}\z") && s.Trim().Length != 0, "零件或特征名称无效。");
            return s.Trim();
        }
        static double Number(object v, double lo, double hi) {
            Require(v is int || v is long || v is double || v is decimal, "原生计划必须使用数值，不能用文本代替。");
            double n = Convert.ToDouble(v, CultureInfo.InvariantCulture);
            Require(n >= lo && n <= hi, "原生计划尺寸或体积超出范围。");
            return n;
        }
        static double[][] Coordinates(object raw, int min, int max, double limit) {
            return Items(raw, min, max).Select(p => Items(p, 2, 2).Select(x => Number(x, -limit, limit)).ToArray()).ToArray();
        }
        internal static Plan Read(string file) {
            // Bind the report to precisely the bytes we parsed, including every
            // sketch placement. Two distinct flange patterns can have the same volume.
            string text, sourceSha256;
            using(var input=new FileStream(file,FileMode.Open,FileAccess.Read,FileShare.Read)) {
                Require(input.Length <= 2097152, "建模计划过大。");
                using(var sha=System.Security.Cryptography.SHA256.Create())
                    sourceSha256=BitConverter.ToString(sha.ComputeHash(input)).Replace("-","").ToLowerInvariant();
                input.Position=0;
                using(var reader=new StreamReader(input,new UTF8Encoding(false,true))) text=reader.ReadToEnd();
            }
            var obj = new JavaScriptSerializer { RecursionLimit = 16 }.DeserializeObject(text);
            var j = Fields(obj, "schema units name volume_mm3 bounds features");
            Require(Str(j, "schema") == "cad-skill.sw-native/1" && Str(j, "units") == "mm", "仅支持以毫米计的 cad-skill.sw-native/1 计划。");
            Plan plan = new Plan {
                Name = Label(j), SourceSha256=sourceSha256, Volume = Number(j["volume_mm3"], 1e-12, 1e21),
                Bounds = Items(j["bounds"], 6, 6).Select(x => Number(x, -1e7, 1e7)).ToArray()
            };
            for (int i=0; i<3; i++) Require(plan.Bounds[i] < plan.Bounds[i+3], "模型包围盒无效。");
            var ids = new Dictionary<string,Step>(StringComparer.Ordinal);
            var names = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            int n = 0;
            double last = 0;
            foreach (object raw in Items(j["features"], 1, 64)) {
                bool paired=raw is J && ((J)raw).ContainsKey("counterbore_of");
                J a = Fields(raw, "id name op profile support z depth through centers diameter width height radius points volume_mm3"
                             +(paired?" counterbore_of":""));
                string op = Str(a,"op");
                Require((op=="boss" || op=="cut") && a["through"] is bool, "操作或贯穿标志无效。");
                Step s = new Step {
                    Id=Str(a,"id"), Name=Label(a), Boss=op=="boss", Profile=Str(a,"profile"), Support=Str(a,"support"),
                    Through=(bool)a["through"], Z=Number(a["z"],0,3200000), Depth=Number(a["depth"],0,50000),
                    Diameter=Number(a["diameter"],0,50000), W=Number(a["width"],0,50000), H=Number(a["height"],0,50000),
                    R=Number(a["radius"],0,50000), Volume=Number(a["volume_mm3"],1e-12,1e21),
                    Centers=Coordinates(a["centers"],1,64,4000000), Points=Coordinates(a["points"],0,128,100000)
                };
                Require(Regex.IsMatch(s.Id,@"\A[A-Za-z][A-Za-z0-9_-]{0,31}\z") && !ids.ContainsKey(s.Id) && names.Add(s.Name), "特征名或标识重复或无效。");
                Require(s.Through ? (!s.Boss && s.Depth==0 && s.Support=="") : s.Depth>=0.01, "特征的深度与贯穿方式冲突。");
                if (s.Support!="") {
                    Step support;
                    Require(ids.TryGetValue(s.Support,out support) && support.Boss && Math.Abs(s.Z-(support.Z+support.Depth))<1e-6, "承载面必须来自前面的有效凸台。");
                    s.Parent=support;
                } else Require(s.Z==0 && (s.Boss || s.Through), "缺少盲切支承面或起始面不正确。");
                Require((s.Boss && s.Volume>last) || (!s.Boss && s.Volume<last), "特征体积变化与操作不符。");
                last=s.Volume;
                n+=s.Centers.Length;
                Require(n<=256 && (s.Profile=="circle" || s.Centers.Length==1), "轮廓数量超出范围。");
                Require(s.Profile=="polygon" ? s.Points.Length>=3 : s.Points.Length==0, "轮廓顶点不符合类型。");
                if (s.Profile=="circle") Require(s.Diameter>=0.01, "圆直径不足。");
                else if (s.Profile=="rect") Require(Math.Min(s.W,s.H)>=0.01 && 2*s.R<=Math.Min(s.W,s.H), "矩形或圆角尺寸不正确。");
                else if (s.Profile=="slot") Require(s.W>s.H && s.H>=0.01 && Math.Abs(s.H-2*s.R)<1e-6, "长圆槽尺寸不正确。");
                else if (s.Profile=="polygon") {
                    double area=0;
                    for (int i=0;i<s.Points.Length;i++) {
                        var p=s.Points[i]; var q=s.Points[(i+1)%s.Points.Length];
                        Require(p[0]!=q[0] || p[1]!=q[1], "多边形不能有零长度边。");
                        area+=p[0]*q[1]-p[1]*q[0];
                    }
                    Require(area>0,"多边形顶点应逆时针排列。");
                } else throw new BridgeError("未知截面类型。");
                if(paired) {
                    Step pilot;
                    Require(ids.TryGetValue(Str(a,"counterbore_of"),out pilot) && pilot.Through &&
                            pilot.Profile=="circle" && !s.Boss && !s.Through && s.Profile=="circle" &&
                            s.Diameter>pilot.Diameter+1e-6 && s.Depth<s.Z-1e-6 &&
                            pilot.Centers.Length==s.Centers.Length,
                            "沉孔底孔、深度、直径或孔数不符："+s.Name);
                    for(int i=0;i<s.Centers.Length;i++) {
                        Require(Math.Abs(pilot.Centers[i][0]-s.Centers[i][0])<1e-8 &&
                                Math.Abs(pilot.Centers[i][1]-s.Centers[i][1])<1e-8,
                                "原生建模计划中的沉孔与通孔不同轴："+s.Name);
                    }
                    s.Pilot=pilot;
                }
                ids.Add(s.Id,s);
                plan.Steps.Add(s);
            }
            Require(Math.Abs(plan.Volume-last)<=Math.Max(1e-7,last*1e-9), "末步与总模型体积不一致。");
            int iName=0;
            foreach (Step s in plan.Steps) {
                do { s.Sketch="草图_"+(++iName).ToString("D2",CultureInfo.InvariantCulture)+"_"+s.Id; } while (!names.Add(s.Sketch));
            }
            return plan;
        }
    }

    internal sealed class Step {
        internal string Id, Name, Profile, Support, Sketch;
        internal bool Boss, Through;
        internal double Z, Depth, Diameter, W, H, R, Volume;
        internal double[][] Centers, Points;
        internal Step Parent, Pilot;
        internal bool DependsOn(Step ancestor) {
            for(Step p=Parent;p!=null;p=p.Parent) if(p==ancestor) return true;
            return false;
        }
        internal bool UsedOffset, Reversed;
        internal string DepthParameter, OffsetParameter;
        internal int Segments;
        internal readonly List<Parameter> Parameters = new List<Parameter>();
    }
    internal sealed class Parameter {
        internal string Role, Key;
        internal double Millimeters;
        internal Parameter(string role,string key,double mm) { Role=role; Key=key; Millimeters=mm; }
    }

    // Read the installed constants by name. A guessed ordinal must never toggle a different preference.
    internal static class SwConstants {
        [DllImport("oleaut32.dll", CharSet=CharSet.Unicode, PreserveSig=false)]
        static extern void LoadTypeLibEx(string file,int regKind,[MarshalAs(UnmanagedType.Interface)] out ITypeLib lib);
        internal static string LibraryPath(string raw) {
            string dir=(raw??"").Trim().Trim('"');
            Plan.Require(Regex.IsMatch(dir,@"\A[A-Za-z]:[\\/]"),"SOLIDWORKS 安装目录不是本地绝对路径。");
            if(String.Equals(Path.GetFileName(dir),"SLDWORKS.exe",StringComparison.OrdinalIgnoreCase))
                dir=Path.GetDirectoryName(dir);
            return Path.GetFullPath(Path.Combine(dir,"swconst.tlb"));
        }
        internal static int Lookup(dynamic app,string enumName,string fieldName) {
            string path=LibraryPath((string)app.GetExecutablePath());
            Plan.Require(File.Exists(path),
                "未找到当前 SOLIDWORKS 的 swconst.tlb，无法安全识别软件选项。请修复官方安装。");
            ITypeLib lib;
            LoadTypeLibEx(path,2,out lib); // REGKIND_NONE: do not register anything
            try {
                for(int i=0;i<lib.GetTypeInfoCount();i++) {
                    string kind,doc,help; int context;
                    lib.GetDocumentation(i,out kind,out doc,out context,out help);
                    if(!String.Equals(kind,enumName,StringComparison.OrdinalIgnoreCase)) continue;
                    ITypeInfo info;
                    lib.GetTypeInfo(i,out info);
                    IntPtr a=IntPtr.Zero;
                    try {
                        info.GetTypeAttr(out a);
                        var attr=(CT.TYPEATTR)Marshal.PtrToStructure(a,typeof(CT.TYPEATTR));
                        for(int v=0;v<attr.cVars;v++) {
                            IntPtr p; info.GetVarDesc(v,out p);
                            try {
                                var desc=(CT.VARDESC)Marshal.PtrToStructure(p,typeof(CT.VARDESC));
                                string key; info.GetDocumentation(desc.memid,out key,out doc,out context,out help);
                                if(key==fieldName && desc.varkind==CT.VARKIND.VAR_CONST)
                                    return Convert.ToInt32(Marshal.GetObjectForNativeVariant(desc.desc.lpvarValue));
                            } finally { info.ReleaseVarDesc(p); }
                        }
                    } finally {
                        if(a!=IntPtr.Zero) info.ReleaseTypeAttr(a);
                        Marshal.ReleaseComObject(info);
                    }
                }
            } finally { Marshal.ReleaseComObject(lib); }
            throw new BridgeError("无法从官方常量库识别 "+fieldName+"。未更改软件选项。");
        }
    }

    // Sketch coordinates are local to the selected planar face, even on a translated face.
    internal sealed class XY {
        double x0,y0,xx,xy,yx,yy;
        internal readonly bool Positive;
        internal readonly bool Swapped;
        static double[] Project(dynamic math,object tr,double x,double y,double z) {
            dynamic p=math.CreatePoint(new double[]{x,y,z});
            return SwBuild.Doubles((object)p.MultiplyTransform(tr).ArrayData);
        }
        internal XY(dynamic math,dynamic sketch,double z) {
            object tr=sketch.ModelToSketchTransform;
            var o=Project((object)math,tr,0,0,z/1000);
            var u=Project((object)math,tr,0.001,0,z/1000);
            var v=Project((object)math,tr,0,0.001,z/1000);
            x0=o[0]; y0=o[1]; xx=u[0]-x0; xy=u[1]-y0; yx=v[0]-x0; yy=v[1]-y0;
            double det=xx*yy-xy*yx;
            Plan.Require(Math.Abs(o[2])<1e-7 && Math.Abs(u[2])<1e-7 && Math.Abs(v[2])<1e-7 &&
                Math.Abs(Math.Abs(det)-1e-6)<1e-11,"承载面或草图变换与计划的 XY 平面不符。");
            Positive=det>0; Swapped=Math.Abs(xx)<1e-9;
        }
        internal bool Aligned { get { return Swapped || Math.Abs(xy)<1e-9; } }
        internal double X(double x,double y) { return x0+xx*x+yx*y; }
        internal double Y(double x,double y) { return y0+xy*x+yy*y; }
    }
    internal sealed class DimRequest {
        internal readonly string Role;
        internal readonly double Value, X, Y;
        internal readonly int Kind;
        internal readonly object[] Entities;
        internal DimRequest(string role, int type, double value, double x,double y,params object[] entities) {
            Role=role; Kind=type; Value=value; X=x; Y=y; Entities=entities;
        }
    }
    internal sealed class PathEdge {
        internal object Entity;
        internal bool Arc;
        internal double X0,Y0,X1,Y1;
    }

    internal sealed partial class SwBuild {
        readonly dynamic app;
        dynamic doc;
        readonly Plan plan;
        readonly Report report;
        readonly int dimPreference,partTemplatePreference;
        readonly bool modern;
        readonly List<object> originals = new List<object>();
        string currentPath="";
        object front;
        internal SwBuild(object application, Plan input, Report output, int preference, int partTemplate, bool useSaveAs3) {
            app=application; plan=input; report=output; dimPreference=preference; partTemplatePreference=partTemplate; modern=useSaveAs3;
        }
        internal static object[] Objects(object data) {
            if (data==null) return new object[0];
            Array a=data as Array;
            Plan.Require(a!=null,"SOLIDWORKS 返回了不支持的数组类型。");
            return a.Cast<object>().ToArray();
        }
        internal static double[] Doubles(object data) {
            return Objects(data).Select(v=>Convert.ToDouble(v, CultureInfo.InvariantCulture)).ToArray();
        }
        static bool Same(object a,object b) {
            a=ComProxy.Unwrap(a); b=ComProxy.Unwrap(b);
            if (a==null || b==null) return false;
            if (Object.ReferenceEquals(a,b)) return true;
            if (!Marshal.IsComObject(a) || !Marshal.IsComObject(b)) return false;
            IntPtr ia=Marshal.GetIUnknownForObject(a);
            try {
                IntPtr ib=Marshal.GetIUnknownForObject(b);
                try { return ia==ib; } finally { Marshal.Release(ib); }
            } finally { Marshal.Release(ia); }
        }
        static bool EqualPath(string a,string b) {
            return String.Equals(a,b,StringComparison.OrdinalIgnoreCase) ||
                (!String.IsNullOrEmpty(a) && !String.IsNullOrEmpty(b) &&
                String.Equals(Path.GetFullPath(a),Path.GetFullPath(b),StringComparison.OrdinalIgnoreCase));
        }
        void Guard() {
            object target=(object)doc;
            Plan.Require(target!=null && Same(target,(object)app.ActiveDoc) && !originals.Any(o=>Same(o,target)),
                "活动文档已切换。已停止操作，不会编辑或关闭其他零件。");
            Plan.Require(EqualPath((string)doc.GetPathName(),currentPath),"新零件的保存路径已改变，操作已停止。");
        }
        static string Kind(dynamic f) {
            string t=(string)f.GetTypeName2();
            return t=="ICE" ? (string)f.GetTypeName() : t;
        }
        List<object> Top() {
            var items=new List<object>();
            dynamic f=doc.FirstFeature();
            while(f!=null) {
                Plan.Require(items.Count<8192,"特征列表异常。");
                items.Add((object)f); f=f.GetNextFeature();
            }
            return items;
        }
        static List<object> Children(dynamic f) {
            var items=new List<object>();
            dynamic child=f.GetFirstSubFeature();
            while(child!=null) {
                Plan.Require(items.Count<1024,"子特征列表异常。");
                items.Add((object)child); child=child.GetNextSubFeature();
            }
            return items;
        }
        static string ObjectName(object f) { return (string)((dynamic)f).Name; }
        static string NameFeature(dynamic f,string name) {
            f.Name=name;
            string actual=(string)f.Name;
            Plan.Require(String.Equals(actual,name,StringComparison.Ordinal),"无法命名特征 "+name+"。请检查是否与模板特征重名。");
            return actual;
        }
        object Solid() {
            object[] solids=Objects((object)doc.GetBodies2(0,false));
            Plan.Require(solids.Length==1,"原生模型没有形成唯一的连通实体。");
            return solids[0];
        }
        static double BodyVolume(dynamic body) {
            double[] props=Doubles((object)body.GetMassProperties(1.0));
            Plan.Require(props.Length>=4 && props[3]>0 && !Double.IsInfinity(props[3]),"无法读取原生实体体积。");
            return props[3]*1e9;
        }
        static void VolumeCheck(double expected,double actual) {
            Plan.Require(Math.Abs(expected-actual)<=Math.Max(0.000001,expected*0.008),
                String.Format(CultureInfo.InvariantCulture,"原生体积 {0:G12} mm³ 与预览 {1:G12} mm³ 不一致。",actual,expected));
        }
        static void FeatureHealth(dynamic f,Report r) {
            Plan.Require(!ComProxy.BoolValue((object)f.IsSuppressed()),"原生特征被压缩："+(string)f.Name);
            var warning=new RefBool(false);
            int code=(int)ComProxy.InvokeTyped((object)f,"GetErrorCode2",warning);
            if(code!=0) {
                string message=(string)f.Name+" 的 SOLIDWORKS 特征状态码为 "+code+"。";
                if(warning.Value) r.Warn(message); else throw new BridgeError(message);
            }
        }
        void Rebuild() {
            Guard();
            Plan.Require(ComProxy.BoolValue((object)doc.EditRebuild3()),"活动零件重建失败。");
            Guard();
        }
        static object SupportFace(dynamic body,double z) {
            foreach(dynamic f in Objects((object)body.GetFaces())) {
                dynamic surface=f.GetSurface();
                if(surface==null || !ComProxy.BoolValue((object)surface.IsPlane())) continue;
                double[] normal=Doubles((object)f.Normal), plane=Doubles((object)surface.PlaneParams);
                if(normal.Length==3 && normal[2]>0.9999999 && plane.Length==6 && Math.Abs(plane[5]*1000-z)<1e-5) return f;
            }
            return null;
        }
        XY BeginSketch(Step s) {
            Guard();
            Plan.Require(doc.SketchManager.ActiveSketch==null,"已有草图处于编辑中，停止建模。");
            doc.ClearSelection2(true);
            dynamic face=s.Parent==null ? null : SupportFace(Solid(),s.Z);
            s.UsedOffset=s.Parent!=null && face==null;
            if(face!=null) Plan.Require(ComProxy.BoolValue((object)face.Select4(false,SelectData())),"无法选择承载顶面。");
            else Plan.Require(ComProxy.BoolValue((object)((dynamic)front).Select2(false,0)),"无法选择初始 XY 基准面。");
            Guard();
            doc.SketchManager.InsertSketch(true);
            dynamic sk=doc.SketchManager.ActiveSketch;
            Plan.Require(sk!=null,"未能创建原生二维草图。");
            XY xy=new XY((object)app.GetMathUtility(),(object)sk,face==null?0.0:s.Z);
            s.Reversed=s.Boss ? !xy.Positive : (s.Through ? xy.Positive : !xy.Positive);
            return xy;
        }
        object SelectData() {
            object data=doc.SelectionManager.CreateSelectData();
            Plan.Require(data!=null,"无法创建 SOLIDWORKS 选择数据。");
            return data;
        }
        void Select(object item,bool append) {
            Plan.Require(item!=null && ComProxy.BoolValue((object)((dynamic)item).Select4(append,SelectData())),"未能选取草图实体。");
        }
        void Relation(string type,params object[] selection) {
            Guard();
            doc.ClearSelection2(true);
            for(int i=0;i<selection.Length;i++) Select(selection[i],i!=0);
            Guard();
            doc.SketchAddConstraints(type);
            doc.ClearSelection2(true);
        }
        static object AddLine(dynamic sk,XY xy,List<PathEdge> contour,double x,double y,double x1,double y1) {
            if(Math.Abs(x-x1)+Math.Abs(y-y1)<1e-9) return null;
            object line=sk.CreateLine(xy.X(x,y),xy.Y(x,y),0.0,xy.X(x1,y1),xy.Y(x1,y1),0.0);
            Plan.Require(line!=null,"创建草图线段失败。");
            contour.Add(new PathEdge{Entity=line,X0=x,Y0=y,X1=x1,Y1=y1});
            return line;
        }
        static object AddArc(dynamic sk,XY xy,List<PathEdge> contour,double cx,double cy,double x,double y,double x1,double y1) {
            object arc=sk.CreateArc(xy.X(cx,cy),xy.Y(cx,cy),0.0,xy.X(x,y),xy.Y(x,y),0.0,
                xy.X(x1,y1),xy.Y(x1,y1),0.0,(short)(xy.Positive?1:-1));
            Plan.Require(arc!=null,"创建草图圆弧失败。");
            contour.Add(new PathEdge{Entity=arc,Arc=true,X0=x,Y0=y,X1=x1,Y1=y1});
            return arc;
        }
        static void Outline(object sk,Step s,XY xy,List<PathEdge> edges,List<DimRequest> requests) {
            if (s.Profile=="polygon") {
                for(int i=0;i<s.Points.Length;i++){
                    double[] p=s.Points[i],q=s.Points[(i+1)%s.Points.Length];
                    AddLine(sk,xy,edges,p[0],p[1],q[0],q[1]);
                }
                return;
            }
            double x=s.Centers[0][0], y=s.Centers[0][1], r=s.R, x0=x-s.W/2, x1=x+s.W/2, y0=y-s.H/2, y1=y+s.H/2;
            object bottom=AddLine(sk,xy,edges,x0+r,y0,x1-r,y0), left=null,right=null;
            bool slot=Math.Abs(s.H-2*r)<1e-8;
            bool vslot=Math.Abs(s.W-2*r)<1e-8;
            if(slot) AddArc(sk,xy,edges,x1-r,y,x1-r,y0,x1-r,y1);
            else {
                if(r>0 && !vslot) AddArc(sk,xy,edges,x1-r,y0+r,x1-r,y0,x1,y0+r);
                if(vslot) AddArc(sk,xy,edges,x,y0+r,x0,y0+r,x1,y0+r);
                right=AddLine(sk,xy,edges,x1,y0+r,x1,y1-r);
                if(r>0 && !vslot) AddArc(sk,xy,edges,x1-r,y1-r,x1,y1-r,x1-r,y1);
            }
            object top=AddLine(sk,xy,edges,x1-r,y1,x0+r,y1);
            if(slot) AddArc(sk,xy,edges,x0+r,y,x0+r,y1,x0+r,y0);
            else {
                if(vslot) AddArc(sk,xy,edges,x,y1-r,x1,y1-r,x0,y1-r);
                if(r>0 && !vslot) AddArc(sk,xy,edges,x0+r,y1-r,x0+r,y1,x0,y1-r);
                left=AddLine(sk,xy,edges,x0,y1-r,x0,y0+r);
                if(r>0 && !vslot) AddArc(sk,xy,edges,x0+r,y0+r,x0,y0+r,x0+r,y0);
            }
            if(!xy.Aligned) return;
            double margin=Math.Max(2,Math.Min(s.W,s.H)*0.15);
            if(left!=null && right!=null)
                requests.Add(new DimRequest("width",xy.Swapped?12:11,s.W,xy.X(x,y0-margin),xy.Y(x,y0-margin),left,right));
            if(bottom!=null && top!=null)
                requests.Add(new DimRequest("height",xy.Swapped?11:12,s.H,xy.X(x1+margin,y),xy.Y(x1+margin,y),bottom,top));
            if(slot && bottom!=null)
                requests.Add(new DimRequest("straight_length",xy.Swapped?12:11,s.W-2*r,xy.X(x,y0-margin),xy.Y(x,y0-margin),bottom));
            if(vslot && left!=null)
                requests.Add(new DimRequest("straight_length",xy.Swapped?11:12,s.H-2*r,xy.X(x1+margin,y),xy.Y(x1+margin,y),left));
        }
    }

    internal sealed partial class SwBuild {
        static double Mm(dynamic dimension) {
            object raw=dimension.GetSystemValue3(1,null);
            if(raw is Array) {
                var nums=Doubles(raw);
                Plan.Require(nums.Length==1,"当前配置返回了多组尺寸值。");
                return nums[0]*1000;
            }
            Plan.Require(raw!=null,"无法读取模型尺寸。");
            return Convert.ToDouble(raw,CultureInfo.InvariantCulture)*1000;
        }
        static bool Near(double a,double b) { return Math.Abs(a-b)<=Math.Max(1e-5,Math.Abs(b)*1e-8); }
        static void CheckDimension(dynamic target, double mm, string label) {
            Plan.Require(target!=null && Near(Mm((object)target),mm),"尺寸回读不符："+label);
            Plan.Require(!ComProxy.BoolValue((object)target.ReadOnly) && (int)target.DrivenState==2,"尺寸不是可改的驱动尺寸："+label);
        }
        void WithSilentDimensions(Action create) {
            Guard();
            bool original=ComProxy.BoolValue((object)app.GetUserPreferenceToggle(dimPreference));
            J audit=new J{{"name","swInputDimValOnCreate"},{"original",original},{"changed",false},{"restored",false}};
            report.Preferences.Add(audit);
            try {
                if(original) {
                    // This is the one documented application toggle to suppress an input dialog.
                    // Keep the scope limited to the actual dimension calls, never rebuilding or saving.
                    app.SetUserPreferenceToggle(dimPreference,false);
                    audit["changed"]=true;
                    Plan.Require(!ComProxy.BoolValue((object)app.GetUserPreferenceToggle(dimPreference)),"无法切换到无输入框的标注模式。");
                }
                create();
            } finally {
                if(original) {
                    // A busy desktop can reject several back-to-back COM calls.
                    // Retry only the idempotent restoration, never a modeling or save call.
                    foreach(int delay in new[]{0,100,250,500}) {
                        if(delay!=0) System.Threading.Thread.Sleep(delay);
                        try {
                            app.SetUserPreferenceToggle(dimPreference,original);
                            if(ComProxy.BoolValue((object)app.GetUserPreferenceToggle(dimPreference))==original) { audit["restored"]=true; break; }
                        } catch(Exception e) { audit["last_restore_error"]=e.Message; }
                    }
                } else audit["restored"]=true;
                if(!(bool)audit["restored"]) {
                    report.Warn("请在 SOLIDWORKS 系统选项中恢复创建尺寸时输入数值，原值为开启。");
                    throw new BridgeError("无法确认已恢复 SOLIDWORKS 的 swInputDimValOnCreate，已停止。");
                }
            }
        }
        static bool CenterIsFixed(dynamic point) {
            foreach(dynamic rel in Objects((object)point.GetRelations()))
                if(rel!=null && (int)rel.GetRelationType()==17) return true;
            return false;
        }
        static object CirclePoint(object arc,object sketch,double x,double y) {
            object point=null;
            try { if(arc!=null) point=((dynamic)arc).GetCenterPoint2(); }
            catch(Microsoft.CSharp.RuntimeBinder.RuntimeBinderException) { }
            catch(MissingMemberException) { }
            catch(COMException ex) {
                if(ex.ErrorCode!=unchecked((int)0x80020003) && ex.ErrorCode!=unchecked((int)0x80020006)) throw;
            }
            // Some dispatch interfaces expose ISketchSegment only. A circle-only sketch
            // has an unambiguous center point at each expected coordinate.
            if(point==null) {
                object[] hits=Objects((object)((dynamic)sketch).GetSketchPoints2()).Where(p =>
                    Math.Abs((double)((dynamic)p).X-x)<1e-8 && Math.Abs((double)((dynamic)p).Y-y)<1e-8).ToArray();
                Plan.Require(hits.Length==1,"无法唯一定位圆的圆心点。");
                point=hits[0];
            }
            return point;
        }
        void FixCircleCenters(Step step, XY xy,List<DimRequest> requests) {
            if(step.Profile!="circle") return;
            dynamic sketch=doc.SketchManager.ActiveSketch;
            for(int n=0;n<requests.Count;n++) {
                Guard();
                double[] c=step.Centers[n];
                object point=CirclePoint(requests[n].Entities[0],(object)sketch,xy.X(c[0],c[1]),xy.Y(c[0],c[1]));
                if(CenterIsFixed(point)) continue;
                // Constrain the center point only, never the arc or its radius.
                try { sketch.RelationManager.AddRelation(new object[]{point},17); }
                catch(Microsoft.CSharp.RuntimeBinder.RuntimeBinderException) { }
                catch(MissingMemberException) { }
                catch(COMException) { }
                if(!CenterIsFixed(point)) {
                    Relation("sgFIXED",point);
                    report.Warn(step.Sketch+" 使用了点选择方式添加圆心固定关系。");
                }
                Plan.Require(CenterIsFixed(point),"无法建立圆心固定关系，已停止以防孔位漂移。");
            }
        }
        int VerifyCircleCenters(Step step,object sk,object[] segments,double expectedZ) {
            if(step.Profile!="circle") return 0;
            XY xy=new XY((object)app.GetMathUtility(),sk,step.UsedOffset?0.0:expectedZ);
            var expected=step.Centers.Select(p=>new double[]{xy.X(p[0],p[1]),xy.Y(p[0],p[1])}).ToList();
            object[] points=null;
            try {
                points=segments.Select(o=>(object)((dynamic)o).GetCenterPoint2()).ToArray();
                if(points.Any(p=>p==null)) points=null;
            } catch(Microsoft.CSharp.RuntimeBinder.RuntimeBinderException) { points=null; }
            catch(MissingMemberException) { points=null; }
            catch(COMException ex) {
                if(ex.ErrorCode!=unchecked((int)0x80020003) && ex.ErrorCode!=unchecked((int)0x80020006)) throw;
                points=null;
            }
            if(points==null) points=expected.Select(p=>CirclePoint(null,sk,p[0],p[1])).ToArray();
            foreach(object point in points) {
                double x=(double)((dynamic)point).X, y=(double)((dynamic)point).Y;
                int index=expected.FindIndex(c=>Math.Abs(c[0]-x)<1e-8 && Math.Abs(c[1]-y)<1e-8);
                Plan.Require(index>=0,"圆心位置与原始计划不符："+step.Sketch);
                Plan.Require(CenterIsFixed(point),"没有读回圆心点的固定关系："+step.Sketch);
                expected.RemoveAt(index);
            }
            Plan.Require(expected.Count==0,"圆心数量不完整。");
            return points.Length;
        }
        void DimensionSketch(Step s,List<DimRequest> requests) {
            if(requests.Count==0) return;
            WithSilentDimensions(delegate {
                foreach(var req in requests) {
                    Guard();
                    doc.ClearSelection2(true);
                    for(int i=0;i<req.Entities.Length;i++) Select(req.Entities[i],i!=0);
                    var result=new RefInt(-1);
                    object extension=doc.Extension;
                    Guard();
                    dynamic display=ComProxy.InvokeTyped(extension,"AddSpecificDimension",req.X,req.Y,0.0,req.Kind,result);
                    Guard();
                    int error=result.Value;
                    Plan.Require(display!=null && error==0,"添加 "+s.Name+" 的草图尺寸失败："+req.Role+"，错误码 "+error+"。");
                    dynamic d=display.GetDimension2(0);
                    CheckDimension((object)d,req.Value,s.Name+" / "+req.Role);
                    string key=(string)d.Name;
                    Plan.Require(!String.IsNullOrWhiteSpace(key),"无法读取新尺寸的标识。");
                    s.Parameters.Add(new Parameter(req.Role,key+"@"+s.Sketch,req.Value));
                    doc.ClearSelection2(true);
                }
            });
        }
        // AddToDB suppresses auto-inference. Connect the contour explicitly so later dimension
        // changes do not separate a corner from the line or arc on either side of it.
        void Constrain(Step s,XY xy,List<PathEdge> edges) {
            for(int i=0;i<edges.Count;i++) {
                PathEdge a=edges[i], b=edges[(i+1)%edges.Count];
                dynamic left=a.Entity,right=b.Entity;
                object end=left.GetEndPoint2(), start=right.GetStartPoint2();
                if(!Same(end,start)) Relation("sgCOINCIDENT",end,start);
                if(!a.Arc && s.Profile!="polygon" && xy.Aligned)
                    Relation(((a.Y0==a.Y1)!=xy.Swapped)?"sgHORIZONTAL":"sgVERTICAL",a.Entity);
                if(a.Arc!=b.Arc) Relation("sgTANGENT",a.Entity,b.Entity);
            }
        }
        object Sketch(Step s) {
            report.Phase("sketch",s);
            var oldNames=new HashSet<string>(Top().Select(ObjectName),StringComparer.OrdinalIgnoreCase);
            XY xy=BeginSketch(s);
            dynamic sk=doc.SketchManager;
            var contour=new List<PathEdge>();
            var dims=new List<DimRequest>();
            bool initial=ComProxy.BoolValue((object)sk.AddToDB);
            try {
                sk.AddToDB=true;
                if(s.Profile=="circle") {
                    double r=s.Diameter/2;
                    int j=0;
                    foreach(var c in s.Centers) {
                        object item=sk.CreateCircleByRadius(xy.X(c[0],c[1]),xy.Y(c[0],c[1]),0.0,r/1000);
                        Plan.Require(item!=null,"圆轮廓创建失败。");
                        dims.Add(new DimRequest("diameter_"+(++j),6,s.Diameter,
                            xy.X(c[0]+1.35*r,c[1]+1.25*r),xy.Y(c[0]+1.35*r,c[1]+1.25*r),item));
                    }
                } else Outline((object)sk,s,xy,contour,dims);
            } finally { sk.AddToDB=initial; }
            s.Segments=s.Profile=="circle"?s.Centers.Length:contour.Count;
            Plan.Require(s.Segments>0,"未生成有效草图轮廓。");
            Guard();
            Constrain(s,xy,contour);
            FixCircleCenters(s,xy,dims);
            DimensionSketch(s,dims);
            Plan.Require(sk.ActiveSketch!=null && Objects((object)sk.ActiveSketch.GetSketchSegments()).Length==s.Segments,
                "草图段数与计划不一致。");
            Guard();
            doc.ClearSelection2(true);
            sk.InsertSketch(true);
            Plan.Require(sk.ActiveSketch==null,"无法退出原生草图。");
            List<object> found=Top().Where(f=>!oldNames.Contains(ObjectName(f)) && Kind(f)=="ProfileFeature").ToList();
            Plan.Require(found.Count==1,"未能唯一识别新建的二维草图。");
            NameFeature(found[0],s.Sketch);
            doc.ClearSelection2(true);
            Plan.Require(ComProxy.BoolValue((object)((dynamic)found[0]).Select2(false,0)),"未能选择已创建的草图。");
            return found[0];
        }
        object Extrusion(Step s) {
            report.Phase("feature",s);
            Guard();
            int start=s.UsedOffset?3:0;
            double z=s.UsedOffset?s.Z/1000:0;
            double depth=s.Depth/1000;
            dynamic fm=doc.FeatureManager;
            Guard();
            object made;
            if(s.Boss) {
                made=fm.FeatureExtrusion3(true,false,s.Reversed,0,0,depth,0.0,
                    false,false,false,false,0.0,0.0,false,false,false,false,
                    true,true,true,start,z,false);
            } else {
                made=fm.FeatureCut4(true,false,s.Reversed,s.Through?1:0,0,depth,0.0,
                    false,false,false,false,0.0,0.0,false,false,false,false,
                    false,true,true,false,false,false,start,z,s.UsedOffset,false);
            }
            Plan.Require(made!=null,"SOLIDWORKS 无法生成"+(s.Boss?"凸台":"切除")+"。请检查承载面、方向及轮廓。");
            NameFeature(made,s.Name);
            Rebuild();
            FeatureHealth(made,report);
            return made;
        }
        // Resolve the depth by its actual value. With an offset, D1 and D2 are not
        // interchangeable. Disambiguate equal values by a reversible definition probe.
        List<string> FindParameters(Step s,double value) {
            var keys=new List<string>();
            for(int i=1;i<=6;i++) {
                string key="D"+i+"@"+s.Name;
                dynamic parameter=doc.Parameter(key);
                if(parameter!=null && Near(Mm((object)parameter),value)) keys.Add(key);
            }
            return keys;
        }
        static void WriteDimension(dynamic dimension,double mm) {
            int status=dimension.SetSystemValue3(mm/1000,1,null);
            Plan.Require(status==0,"修改原生尺寸失败，SetSystemValue3 状态码 "+status+"。");
        }
        void ResolveParameters(Step s,dynamic made) {
            if(s.Through) return;
            var keys=FindParameters(s,s.Depth);
            Plan.Require(keys.Count>0,"没有找到拉伸深度的驱动尺寸："+s.Name);
            if(keys.Count==1) s.DepthParameter=keys[0];
            else {
                Guard();
                foreach(string key in keys) {
                    object parameter=doc.Parameter(key);
                    CheckDimension(parameter,s.Depth,key);
                    double delta=Math.Max(0.0002,s.Depth*1e-5);
                    try {
                        WriteDimension(parameter,s.Depth+delta);
                        Rebuild();
                        dynamic def=made.GetDefinition();
                        if(def!=null && Near((double)def.GetDepth(true)*1000,s.Depth+delta)) s.DepthParameter=key;
                    } finally {
                        Guard(); WriteDimension((object)doc.Parameter(key),s.Depth); Rebuild();
                    }
                    if(s.DepthParameter!=null) break;
                }
            }
            Plan.Require(s.DepthParameter!=null,"无法区分起点偏移和拉伸深度。");
            s.Parameters.Add(new Parameter("depth",s.DepthParameter,s.Depth));
            if(!s.UsedOffset) return;
            var offsets=FindParameters(s,s.Z).Where(k=>k!=s.DepthParameter).ToList();
            Plan.Require(offsets.Count==1,"没有唯一的原生起点偏移尺寸。");
            s.OffsetParameter=offsets[0];
            var refs=new List<string>();
            for(Step p=s.Parent;p!=null;p=p.Parent) {
                Plan.Require(!String.IsNullOrEmpty(p.DepthParameter),"上游拉伸深度未解析。");
                refs.Add("\""+p.DepthParameter+"\"");
            }
            string equation="\""+s.OffsetParameter+"\"="+String.Join("+",refs.ToArray());
            dynamic equations=doc.GetEquationMgr();
            Plan.Require(equations!=null && (int)equations.Add2(-1,equation,true)>=0,"承载偏移与上游厚度方程创建失败。");
            Rebuild();
        }
        static void CheckFeatureType(Step s,object feat) {
            string t=Kind(feat);
            bool boss=t=="Boss" || t=="BaseBody" || t=="Extrusion" || t=="BossExtrude";
            bool cut=t=="Cut" || t=="CutExtrude";
            Plan.Require(s.Boss?boss:cut,"特征类型不匹配："+s.Name+" / "+t);
        }
        void CheckDefinition(Step s,dynamic feature,double? expectedZ=null) {
            CheckFeatureType(s,(object)feature);
            dynamic def=feature.GetDefinition();
            Plan.Require(def!=null,"无法读取原生拉伸定义："+s.Name);
            int ending=(int)def.GetEndCondition(true);
            Plan.Require(ending==(s.Through?1:0),"拉伸终止条件回读不符："+s.Name);
            if(!s.Through) Plan.Require(Near((double)def.GetDepth(true)*1000,s.Depth),"拉伸深度回读不符："+s.Name);
            if(s.UsedOffset) {
                Plan.Require((int)def.FromType==3 && Near((double)def.FromOffsetDistance*1000,expectedZ??s.Z),
                    "起点偏移与承载面高度不符："+s.Name);
            }
        }
        J CheckSketch(Step s,dynamic f,double? expectedZ=null) {
            FeatureHealth((object)f,report);
            Plan.Require(Kind((object)f)=="ProfileFeature","未识别到二维草图："+s.Sketch);
            dynamic sk=f.GetSpecificFeature2();
            Plan.Require(sk!=null,"无法读取原生草图："+s.Sketch);
            object[] segments=Objects((object)sk.GetSketchSegments());
            Plan.Require(segments.Length==s.Segments,"草图实体数不匹配："+s.Sketch);
            int state=(int)sk.GetConstrainedStatus();
            Plan.Require(state!=4 && state!=5 && state!=6,"草图过约束或无解："+s.Sketch);
            if(state!=3) report.Warn(s.Sketch+" 的约束状态为 "+state+"，未确认完全约束。");
            int centers=VerifyCircleCenters(s,(object)sk,segments,expectedZ??s.Z);
            return new J{{"name",s.Sketch},{"segments",segments.Length},{"constraint_status",state},
                {"fully_constrained",state==3},{"verified_fixed_circle_centers",centers}};
        }
        List<J> CheckParameters(Step s,Parameter trial=null,double trialMm=0) {
            var checkedDims=new List<J>();
            foreach(Parameter p in s.Parameters) {
                dynamic d=doc.Parameter(p.Key);
                CheckDimension((object)d,p==trial?trialMm:p.Millimeters,p.Key);
                checkedDims.Add(new J{{"key",p.Key},{"role",p.Role},{"value_mm",Mm((object)d)},{"driving",true},{"read_only",false}});
            }
            return checkedDims;
        }
        void BuildActivities() {
            double prior=0;
            foreach(Step s in plan.Steps) {
                object sk=Sketch(s);
                object made=Extrusion(s);
                ResolveParameters(s,made);
                report.Phase("step_verification",s);
                CheckDefinition(s,made);
                double volume=BodyVolume(Solid());
                VolumeCheck(s.Volume,volume);
                Plan.Require(s.Boss?volume>prior:volume<prior,"该步未产生预期的增材或减材结果。");
                prior=volume;
                report.Steps.Add(new J{{"id",s.Id},{"name",s.Name},{"type",Kind(made)},{"profile",s.Profile},
                    {"sketch",CheckSketch(s,sk)},{"dimensions",CheckParameters(s)},{"volume_mm3",volume},
                    {"direction_reversed",s.Reversed},{"support",s.Support},{"offset_parameter",s.OffsetParameter},
                    {"attachment",s.UsedOffset?"offset_equation":(s.Parent==null?"front_plane":"planar_face")}});
            }
        }
    }

    internal sealed partial class SwBuild {
        static double[] Bounds(dynamic body) {
            var b=new double[6];
            for(int n=0;n<6;n++) {
                double sign=n<3?-1:1;
                RefDouble x=new RefDouble(Double.NaN),y=new RefDouble(Double.NaN),z=new RefDouble(Double.NaN);
                bool ok=ComProxy.BoolValue(ComProxy.InvokeTyped((object)body,"GetExtremePoint",
                    n%3==0?sign:0.0,n%3==1?sign:0.0,n%3==2?sign:0.0,x,y,z));
                Plan.Require(ok && new[]{x,y,z}.All(p=>!Double.IsNaN(p.Value) && !Double.IsInfinity(p.Value)),
                    "无法确定原生实体的几何极点。");
                b[n]=(n%3==0?x.Value:n%3==1?y.Value:z.Value)*1000;
            }
            return b;
        }
        // Keep in sync with sw_delivery._part_container. Assemblies and drawings
        // can use these containers too. Check the actual document with IModelDoc2.
        static bool PartContainer(byte[] h,long length) {
            if(length<512 || h.Length<84) return false;
            byte[] signature={0xd0,0xcf,0x11,0xe0,0xa1,0xb1,0x1a,0xe1};
            if(h.Take(8).SequenceEqual(signature)) {
                int major=BitConverter.ToUInt16(h,26), shift=BitConverter.ToUInt16(h,30);
                return ((major==3 && shift==9) || (major==4 && shift==12)) &&
                    BitConverter.ToUInt16(h,28)==0xfffe && BitConverter.ToUInt16(h,32)==6 &&
                    BitConverter.ToUInt32(h,44)>0 && length>=3L*(1<<shift);
            }
            if(h[4]!=0 || h[5]!=0 || h[6]!=0 || h[7]!=4) return false;
            // Modern files have a variable prefix. Read only the first entry
            // header, never inflate or allocate from untrusted length fields.
            for(int m=8;m<=58;m++) {
                if(h[m]!=20 || h[m+1]!=0 || h[m+2]!=6 || h[m+3]!=0 || h[m+4]!=8 || h[m+5]!=0) continue;
                long compressed=BitConverter.ToUInt32(h,m+14), original=BitConverter.ToUInt32(h,m+18);
                long name=BitConverter.ToUInt32(h,m+22);
                return compressed>0 && original>0 && name>=1 && name<=512 && m+26+name+compressed<=length;
            }
            return false;
        }
        static void PartFile(string file) {
            Plan.Require(String.Equals(Path.GetExtension(file),".SLDPRT",StringComparison.OrdinalIgnoreCase) &&
                File.Exists(file) && (File.GetAttributes(file)&FileAttributes.ReparsePoint)==0,"未生成本地零件文件。");
            using(var stream=new FileStream(file,FileMode.Open,FileAccess.Read,FileShare.ReadWrite|FileShare.Delete))
            using(var reader=new BinaryReader(stream))
                Plan.Require(PartContainer(reader.ReadBytes(84),stream.Length),"零件文件不完整，或无法识别原生文档结构。");
        }
        void CheckPartType() {
            // doc.GetType() would otherwise bind to System.Object.GetType().
            object kind=ComProxy.InvokeTyped((object)doc,"GetType");
            Plan.Require(kind is int && (int)kind==1,"SOLIDWORKS 未确认当前文档为原生零件。");
            report.DocumentTypes.Add((int)kind);
        }
        static string Fingerprint(string file) {
            using(var stream=new FileStream(file,FileMode.Open,FileAccess.Read,FileShare.ReadWrite|FileShare.Delete))
            using(var sha=System.Security.Cryptography.SHA256.Create())
                return BitConverter.ToString(sha.ComputeHash(stream)).Replace("-","").ToLowerInvariant();
        }
        // CloseDoc can also close non-active hidden documents. Never call it in
        // that situation. Recheck the inventory just before each staging close.
        object[] VisibleDocuments() {
            object[] documents=Objects((object)app.GetDocuments());
            Plan.Require(documents.Length==(int)app.GetDocumentCount(),"打开文档的数量已改变，已停止操作。");
            foreach(object other in documents) {
                if(Same(other,(object)doc)) continue;
                if(other==null || !ComProxy.BoolValue((object)((dynamic)other).Visible)) {
                    report.Data["stop_reason"]="hidden_document";
                    throw new BridgeError("发现后台隐藏文档，为保护现有工作已停止。请使用无其他文档的 SOLIDWORKS 会话。");
                }
            }
            return documents;
        }
        void NewPart() {
            report.Phase("new_document");
            string template=(string)app.GetUserPreferenceStringValue(partTemplatePreference);
            Plan.Require(!String.IsNullOrWhiteSpace(template) && Path.IsPathRooted(template) &&
                String.Equals(Path.GetExtension(template),".prtdot",StringComparison.OrdinalIgnoreCase) && File.Exists(template),
                "未找到 SOLIDWORKS 默认零件模板。请在软件中指定可用的零件模板后重试。");
            originals.AddRange(VisibleDocuments());
            object previous=app.ActiveDoc;
            if(previous!=null) originals.Add(previous);
            doc=app.NewDocument(template,0,0.0,0.0);
            Plan.Require(doc!=null,"无法从默认零件模板新建零件。");
            Guard();
            CheckPartType();
            report.Data["new_document"]=true;
            Plan.Require(Objects((object)doc.GetBodies2(0,false)).Length==0 &&
                Objects((object)doc.GetBodies2(1,false)).Length==0 && doc.SketchManager.ActiveSketch==null,
                "默认模板含有已有实体、曲面或活动草图。请改用空白零件模板。");
            var available=Top();
            var names=new HashSet<string>(available.Select(ObjectName),StringComparer.OrdinalIgnoreCase);
            foreach(Step s in plan.Steps) {
                Plan.Require(!names.Contains(s.Name) && !names.Contains(s.Sketch),"模板中已有同名特征："+s.Name);
            }
            foreach(object feature in available) {
                string type=Kind(feature);
                Plan.Require(type!="ProfileFeature" && type!="3DProfileFeature" && type!="Imported" &&
                    type!="Boss" && type!="Cut" && type!="Extrusion","默认模板不为空，请选用空白模板。");
                if(type=="RefPlane" && front==null) {
                    dynamic plane=((dynamic)feature).GetSpecificFeature2();
                    if(plane==null) continue;
                    double[] t=Doubles((object)plane.Transform.ArrayData);
                    if(t.Length>=12 && Math.Abs(t[8])>0.999999 && Math.Abs(t[11])<1e-8) front=feature;
                }
            }
            Plan.Require(front!=null,"默认模板没有可用的 XY 基准面。");
        }
        void SaveStagingPart(string path) {
            report.Phase("save");
            Guard(); doc.ClearSelection2(true); Rebuild();
            Plan.Require(!File.Exists(path) && !Directory.Exists(path),"暂存目录已有同名零件。");
            RefInt errors=new RefInt(-1),warnings=new RefInt(0);
            var noData=new DispatchNull();
            object ext=doc.Extension;
            Guard();
            bool ok=ComProxy.BoolValue(modern
                ?ComProxy.InvokeTyped(ext,"SaveAs3",path,0,1,noData,noData,errors,warnings)
                :ComProxy.InvokeTyped(ext,"SaveAs",path,0,1,noData,errors,warnings));
            int error=errors.Value,warning=warnings.Value;
            report.Data["save_errors"]=error; report.Data["save_warnings"]=warning;
            if(warning!=0) report.Warn("保存时 SOLIDWORKS 返回警告位掩码 "+warning+"。");
            Plan.Require(ok && error==0,"零件保存失败，SOLIDWORKS 错误位掩码 "+error+"。");
            // swFileSaveWarning_e: rebuild error, needs rebuild, missing OLE, view only or invalid XML.
            Plan.Require((warning & (1|2|0x200|0x400|0x800))==0,"保存时报告重建、内容或编辑权限异常。");
            currentPath=path;
            Guard();
            Plan.Require(!ComProxy.BoolValue((object)doc.GetSaveFlag()),"SOLIDWORKS 报告保存后仍有未保存的修改。");
            report.Data["saved"]=true;
        }
        void CheckNotOpen(string path) {
            string baseName=Path.GetFileNameWithoutExtension(path);
            foreach(dynamic f in Objects((object)app.GetDocuments())) {
                string title=(string)f.GetTitle();
                Plan.Require(!EqualPath((string)f.GetPathName(),path) &&
                    !String.Equals(Path.GetFileNameWithoutExtension(title),baseName,StringComparison.OrdinalIgnoreCase) &&
                    !String.Equals(title,baseName,StringComparison.OrdinalIgnoreCase),
                    "已有同名文档处于打开状态，请选择新的文件名。");
            }
        }
        void CloseOwn() {
            Guard();
            string name=doc.GetTitle();
            Plan.Require(!String.IsNullOrWhiteSpace(currentPath) && !String.IsNullOrWhiteSpace(name) &&
                (String.Equals(name,Path.GetFileName(currentPath),StringComparison.OrdinalIgnoreCase) ||
                String.Equals(name,Path.GetFileNameWithoutExtension(currentPath),StringComparison.OrdinalIgnoreCase)),
                "当前零件标题与暂存路径不符，已保留窗口。");
            int count=0;
            foreach(dynamic other in VisibleDocuments()) {
                if(String.Equals((string)other.GetTitle(),name,StringComparison.OrdinalIgnoreCase)) {
                    Plan.Require(Same((object)other,(object)doc),"存在同名文档，未执行关闭。"); count++;
                }
            }
            Plan.Require(count==1,"无法唯一识别需关闭的暂存零件。");
            Guard();
            app.CloseDoc(name);
            doc=null;
            CheckNotOpen(currentPath);
        }
        void Reopen(string path) {
            CheckNotOpen(path);
            RefInt errors=new RefInt(-1),warnings=new RefInt(0);
            currentPath=path;
            doc=ComProxy.InvokeTyped((object)app,"OpenDoc6",path,1,1,"",errors,warnings);
            int error=errors.Value,warning=warnings.Value;
            report.Data["open_errors"]=error; report.Data["open_warnings"]=warning;
            if((string)report.Data["phase"]=="probe_reopen") report.Data["probe_open_warnings"]=warning;
            if(warning!=0) report.Warn("重开时 SOLIDWORKS 返回警告位掩码 "+warning+"。");
            Plan.Require(doc!=null && error==0 && EqualPath((string)doc.GetPathName(),path),
                "无法重开本次保存的零件，SOLIDWORKS 错误位掩码 "+error+"。");
            Plan.Require(!originals.Any(o=>Same(o,(object)doc)),"重开时解析到已有文档，操作终止。");
            // swFileLoadWarning_e: unresolved base part, already open, view only,
            // automatic repair or missing references cannot qualify a new standalone part.
            Plan.Require((warning & (0x40|0x80|0x200|0x40000|0x80000|0x100000))==0,"重开时报告文档冲突、修复或缺失引用。");
            CheckPartType();
            if(!Same((object)doc,(object)app.ActiveDoc)) {
                var activateError=new RefInt(-1);
                object actual=ComProxy.InvokeTyped((object)app,"ActivateDoc3",Path.GetFileName(path),false,1,activateError);
                Plan.Require(Same(actual,(object)doc) && activateError.Value==0,"无法激活新零件。");
            }
            Guard();
            Plan.Require(!ComProxy.BoolValue((object)doc.IsOpenedReadOnly()),"重新打开的零件为只读，不能确认尺寸可编辑。");
            Rebuild();
        }
        // A volume change alone does not establish that the paired sketches
        // followed the new support height or remained coaxial. Inspect both
        // sides on the staging copy before restoring its original dimension.
        int ProbePairs(Step first,double delta,Parameter trial=null,double trialMm=0) {
            var pairs=plan.Steps.Where(p=>p.Pilot!=null).ToList();
            if(pairs.Count==0) return 0;
            var all=Top();
            int count=0;
            foreach(Step seat in pairs) {
                foreach(Step s in new[]{seat.Pilot,seat}) {
                    Guard();
                    var hits=all.Where(item=>ObjectName(item)==s.Name).ToList();
                    Plan.Require(hits.Count==1,"试改后配对特征缺失或重复："+s.Name);
                    object feature=hits[0];
                    double z=s.Z+(s.DependsOn(first)?delta:0);
                    FeatureHealth(feature,report);
                    CheckDefinition(s,feature,z);
                    CheckParameters(s,trial,trialMm);
                    var kids=Children(feature).Where(k=>ObjectName(k)==s.Sketch).ToList();
                    Plan.Require(kids.Count==1,"试改后缺少配对草图："+s.Sketch);
                    CheckSketch(s,kids[0],z);
                }
                count+=seat.Centers.Length;
            }
            return count;
        }
        void TryChangeDepth() {
            report.Phase("edit_probe");
            Step first=plan.Steps[0];
            string key=first.DepthParameter;
            double next=first.Depth+Math.Max(0.001,first.Depth*0.0005);
            double before=BodyVolume(Solid());
            object dimension=doc.Parameter(key);
            CheckDimension(dimension,first.Depth,key);
            J trial=new J{{"parameter",key},{"original_mm",first.Depth},{"probe_mm",next},
                          {"original_volume_mm3",before},{"restored",false},{"saved_changes",false}};
            report.Data["edit_probe"]=trial;
            Guard();
            try {
                WriteDimension(dimension,next);
                Rebuild();
                CheckDimension((object)doc.Parameter(key),next,key);
                double changed=BodyVolume(Solid());
                trial["probe_volume_mm3"]=changed;
                Plan.Require(Math.Abs(changed-before)>Math.Max(1e-10,before*1e-10),
                    "修改主拉伸尺寸后实体体积未改变，未通过可编辑性验证。");
                trial["paired_centers_checked"]=ProbePairs(first,next-first.Depth);
            } finally {
                Guard();
                WriteDimension((object)doc.Parameter(key),first.Depth);
                Rebuild(); CheckDimension((object)doc.Parameter(key),first.Depth,key);
                double restored=BodyVolume(Solid());
                Plan.Require(Math.Abs(restored-before)<Math.Max(1e-6,before*1e-7),"试改后暂存件体积未恢复。");
                trial["restored"]=true;
            }
            report.Data["edit_probe_verified"]=true;
        }
        // Exercise the first paired through-hole's own driving sketch dimension.
        // Shrinking just one hole leaves the counterbore wall and its peers intact.
        // Neither this edit nor the depth edit is ever saved to the staging file.
        void TryChangeDiameter() {
            Step seat=plan.Steps.FirstOrDefault(s=>s.Pilot!=null);
            if(seat==null) return;
            Step pilot=seat.Pilot;
            report.Phase("diameter_probe",pilot);
            Parameter p=pilot.Parameters.SingleOrDefault(d=>d.Role=="diameter_1");
            Plan.Require(p!=null && Near(p.Millimeters,pilot.Diameter),"未找到配对通孔的驱动直径。");
            double original=p.Millimeters, next=original-Math.Min(0.1,original*0.01);
            Guard();
            object dimension=doc.Parameter(p.Key);
            CheckDimension(dimension,original,p.Key);
            double before=BodyVolume(Solid());
            J trial=new J{{"pilot_id",pilot.Id},{"parameter",p.Key},{"original_mm",original},
                          {"original_volume_mm3",before},{"restored",false},{"saved_changes",false}};
            report.Data["diameter_probe"]=trial;
            try {
                Guard();
                WriteDimension(dimension,next);
                Rebuild();
                object actual=doc.Parameter(p.Key);
                CheckDimension(actual,next,p.Key);
                trial["probe_mm"]=Mm(actual);
                double changed=BodyVolume(Solid());
                trial["probe_volume_mm3"]=changed;
                Plan.Require(changed>before+Math.Max(1e-10,before*1e-10),"减小通孔直径后实体体积未增加。");
                trial["paired_centers_checked"]=ProbePairs(plan.Steps[0],0,p,next);
            } finally {
                Guard();
                WriteDimension((object)doc.Parameter(p.Key),original);
                Rebuild();
                object restored=doc.Parameter(p.Key);
                CheckDimension(restored,original,p.Key);
                trial["restored_mm"]=Mm(restored);
                double volume=BodyVolume(Solid());
                trial["restored_volume_mm3"]=volume;
                Plan.Require(Math.Abs(volume-before)<Math.Max(1e-6,before*1e-7),"恢复通孔直径后暂存件体积不符。");
                ProbePairs(plan.Steps[0],0);
                trial["restored"]=true;
            }
        }
        void VerifyFinal() {
            report.Phase("readback");
            var all=Top();
            int dimCount=0, centerCount=0, lastIndex=-1;
            var links=new List<J>();
            foreach(Step s in plan.Steps) {
                report.Phase("readback",s);
                var hits=all.Where(candidate=>ObjectName(candidate)==s.Name).ToList();
                Plan.Require(hits.Count==1,"重开后缺失或重复的特征："+s.Name);
                object f=hits[0];
                int index=all.IndexOf(f);
                Plan.Require(index>lastIndex,"重开后特征顺序与工作树不一致："+s.Name);
                lastIndex=index;
                FeatureHealth(f,report);
                CheckDefinition(s,f);
                var children=Children(f).Where(k=>ObjectName(k)==s.Sketch).ToList();
                Plan.Require(children.Count==1,"重开后未在特征下找到相应的子草图："+s.Sketch);
                var dims=CheckParameters(s);
                dimCount+=dims.Count;
                J sketch=CheckSketch(s,children[0]);
                centerCount+=(int)sketch["verified_fixed_circle_centers"];
                if(s.Pilot!=null)
                    links.Add(new J{{"pilot_id",s.Pilot.Id},{"counterbore_id",s.Id},
                                    {"centers",sketch["verified_fixed_circle_centers"]}});
                report.Checks.Add(new J{{"id",s.Id},{"name",s.Name},{"type",Kind(f)},
                    {"sketch",sketch},{"dimensions",dims}});
            }
            report.Data["features_verified"]=true;
            report.Data["sketches_verified"]=true;
            report.Data["verified_fixed_circle_centers"]=centerCount;
            report.Data["counterbore_links"]=links;
            Plan.Require(dimCount>0,"重开后未发现驱动尺寸。");
            report.Data["driving_dimensions"]=dimCount;
            report.Data["dimensions_verified"]=true;
            report.Phase("geometry");
            object body=Solid();
            double volume=BodyVolume(body);
            report.Data["volume_mm3"]=volume;
            report.Data["expected_volume_mm3"]=plan.Volume;
            VolumeCheck(plan.Volume,volume);
            report.Data["volume_verified"]=true;
            double[] actual=Bounds(body);
            report.Data["bounds"]=actual;
            for(int n=0;n<6;n++) {
                double span=plan.Bounds[3+n%3]-plan.Bounds[n%3];
                Plan.Require(Math.Abs(actual[n]-plan.Bounds[n])<=Math.Max(0.002,span*0.002),
                    "重开后模型包围盒与建模计划不一致，可能存在方向或定位错误。");
            }
            report.Data["bounds_verified"]=true;
            Guard();
        }
        internal void Execute(string output) {
            string working=Path.Combine(Path.GetDirectoryName(output),"SW_"+Guid.NewGuid().ToString("N").Substring(0,16)+".SLDPRT");
            CheckNotOpen(output); CheckNotOpen(working);
            NewPart();
            BuildActivities();
            SaveStagingPart(working);
            report.Phase("close_staging");
            CloseOwn();
            PartFile(working);
            string hash=Fingerprint(working);
            report.Phase("probe_reopen");
            Reopen(working);
            TryChangeDepth();
            TryChangeDiameter();
            report.Phase("close_probe");
            CloseOwn();
            Plan.Require(hash==Fingerprint(working),"试改期间磁盘文件发生改变。保留暂存件，未交付。");
            report.Phase("publish");
            CheckNotOpen(output);
            // On .NET Framework File.Move fails if the destination exists.
            File.Move(working,output);
            PartFile(output);
            report.Phase("final_reopen");
            Reopen(output);
            report.Data["reopened"]=true;
            VerifyFinal();
            Plan.Require(hash==Fingerprint(output),"最终回读期间磁盘文件发生改变，未通过验收。");
            report.Data["sha256"]=hash;
            report.Data["filename"]=Path.GetFileName(output);
            report.Phase("complete");
        }
    }

    internal sealed class Report {
        internal readonly List<J> Steps=new List<J>(), Checks=new List<J>(), Preferences=new List<J>();
        internal readonly List<string> Warnings=new List<string>();
        internal readonly List<int> DocumentTypes=new List<int>();
        internal readonly J Data;
        internal Report() {
            Data=new J {{"status","failed"},{"message","未完成原生验证。"},{"phase","validation"},
                {"attached",false},{"new_document",false},{"saved",false},{"reopened",false},
                {"features_verified",false},{"sketches_verified",false},{"dimensions_verified",false},
                {"volume_verified",false},{"edit_probe_verified",false},{"steps",Steps},{"readback",Checks},
                {"warnings",Warnings},{"preferences",Preferences},{"document_types",DocumentTypes}};
        }
        internal void Phase(string phase, Step s=null) { Data["phase"]=phase; Data["feature_id"]=s==null?null:s.Id; }
        internal void Warn(string text) { if(!Warnings.Contains(text)) Warnings.Add(text); }
        internal void Result(string state,string message) { Data["status"]=state; Data["message"]=message; }
    }
    internal static class Program {
        static string LocalPath(string raw,string extension) {
            string path=Path.GetFullPath(raw);
            Plan.Require(Regex.IsMatch(path,@"\A[A-Za-z]:\\") && path.IndexOf(':',2)<0 &&
                String.Equals(Path.GetExtension(path),extension,StringComparison.OrdinalIgnoreCase) && path.Length<244,
                "请使用受支持的本地绝对路径和正确的文件扩展名。");
            string basename=Path.GetFileNameWithoutExtension(path);
            Plan.Require(basename.Length>0 && !Regex.IsMatch(basename,@"\A(?:NUL|CON|PRN|AUX|COM[0-9]|LPT[0-9])(?:\.|$)",RegexOptions.IgnoreCase),
                "输出名称不能使用系统设备名。");
            DirectoryInfo dir=new DirectoryInfo(Path.GetDirectoryName(path));
            Plan.Require(dir.Exists,"输出目录尚未建立。");
            for(;dir!=null;dir=dir.Parent) Plan.Require((dir.Attributes&FileAttributes.ReparsePoint)==0,"不接受重解析目录。");
            return path;
        }
        static int[] Version(object app, Report report) {
            string revision=Convert.ToString(((dynamic)app).RevisionNumber());
            report.Data["revision"]=revision;
            string[] parts=revision.Split('.');
            int major=0,minor=0;
            if(parts.Length<2 || !Int32.TryParse(parts[0],out major) || !Int32.TryParse(parts[1],out minor) || major<25)
                throw new BridgeError("需要 SOLIDWORKS 2017 或更高版本的经典桌面版，当前版本号 "+revision+"。","unavailable");
            return new int[]{major,minor};
        }
        static bool Confirm(Plan model,string output) {
            string message="即将在已打开的 SOLIDWORKS 经典桌面版中新建零件。\r\n\r\n"+
                "零件："+model.Name+"\r\n特征："+model.Steps.Count+" 个\r\n文件："+output+"\r\n\r\n"+
                "请先打开 SOLIDWORKS 并完成当前编辑。运行期间请勿切换文档或操作软件。"+
                "程序不启动软件，不修改、保存或关闭已有文档。标注时如有必要会临时关闭输入尺寸提示并立即恢复。"+
                "仅在新零件的暂存副本上试改厚度，有配对沉孔时还会试改通孔直径，恢复后保留成品窗口。\r\n\r\n是否继续？";
            return MessageBox.Show(message,"确认在 SOLIDWORKS 中建模",MessageBoxButtons.YesNo,
                MessageBoxIcon.Question,MessageBoxDefaultButton.Button2,MessageBoxOptions.DefaultDesktopOnly)==DialogResult.Yes;
        }
        static object Attach() {
            try {
                object application=Marshal.GetActiveObject("SldWorks.Application");
                if(application==null) throw new BridgeError("没有可连接的 SOLIDWORKS 经典桌面会话。","unavailable");
                return application;
            } catch(COMException e) {
                throw new BridgeError("未连接到正在运行的 SOLIDWORKS 经典桌面版。请先打开软件并确认双方以同一用户和权限运行。COM 0x"+
                    e.ErrorCode.ToString("X8",CultureInfo.InvariantCulture)+"。","unavailable");
            }
        }
        internal static int Run(string[] args,Func<object> attach,Func<Plan,string,bool> confirm,
                Func<object,string,string,int> preference,bool simulation) {
            Report r=new Report();
            string reportPath=null;
            int code=1;
            r.Data["simulation"]=simulation;
            try {
                bool require2026=args.Length==5 && args[3]=="--confirm" && args[4]=="--require-sw2026";
                Plan.Require(args.Length==3 || (args.Length==4 && args[3]=="--confirm") || require2026,
                    "用法：sw-bridge.exe plan.json NEWFOLDER\\part.SLDPRT report.json [--confirm [--require-sw2026]]");
                reportPath=LocalPath(args[2],".json");
                Plan.Require(!File.Exists(reportPath),"已有报告不能覆盖。");
                string source=LocalPath(args[0],".json");
                string output=LocalPath(args[1],".SLDPRT");
                Plan.Require(!File.Exists(output) && !Directory.Exists(output),"目标零件已存在，拒绝覆盖。");
                Plan plan=Plan.Read(source);
                r.Data["plan_name"]=plan.Name;
                r.Data["plan_sha256"]=plan.SourceSha256;
                r.Data["planned_features"]=plan.Steps.Count;
                if(args.Length>=4) {
                    r.Phase("confirm");
                    if(!confirm(plan,output)) throw new BridgeError("用户已取消，未连接或更改 SOLIDWORKS。","cancelled");
                }
                using(var mutex=new System.Threading.Mutex(false,@"Local\CadSkill.SolidWorks.Native."+ (simulation?"Test":"Live"))) {
                    bool held=false;
                    try {
                        try { held=mutex.WaitOne(0); } catch(System.Threading.AbandonedMutexException) { held=true; }
                        Plan.Require(held,"同一桌面会话已有原生建模任务。");
                        r.Phase("attach");
                        object app=ComProxy.Wrap(attach());
                        if(app==null) throw new BridgeError("没有活动的 SOLIDWORKS 会话。","unavailable");
                        r.Data["attached"]=true;
                        r.Phase("preflight");
                        if(!ComProxy.BoolValue((object)((dynamic)app).UserControl) || !ComProxy.BoolValue((object)((dynamic)app).Visible))
                            throw new BridgeError("当前会话未由用户控制，或不在可见桌面。请手动打开经典桌面版 SOLIDWORKS。","unavailable");
                        int[] v=Version(app,r);
                        if(require2026 && v[0]!=34)
                            throw new BridgeError("本次实测只接受 SOLIDWORKS 2026（内部版本 34），未新建零件。","unavailable");
                        bool modern=v[0]>28 || (v[0]==28 && v[1]>=2);
                        int toggle=plan.Steps.Any(s=>s.Profile!="polygon") ?
                            preference(app,"swUserPreferenceToggle_e","swInputDimValOnCreate") : -1;
                        int template=preference(app,"swUserPreferenceStringValue_e","swDefaultTemplatePart");
                        new SwBuild(app,plan,r,toggle,template,modern).Execute(output);
                        if(simulation) { r.Result("simulated","仅模拟协议测试，未实测原生 CAD。"); code=10; }
                        else {
                            r.Result("verified","原生零件已保存并重开。命名特征、草图、驱动尺寸、主厚度试改、实体体积和包围盒已核对。"+
                                (r.Warnings.Count==0?"":"有 "+r.Warnings.Count+" 项警告，请查看详细报告。"));
                            code=0;
                        }
                    } finally { if(held) mutex.ReleaseMutex(); }
                }
            } catch(BridgeError e) {
                r.Result(e.Status,e.Message);
                if(e.Status=="unavailable") code=2;
                if(e.Status=="cancelled") code=3;
            } catch(Exception e) {
                string phase=Convert.ToString(r.Data["phase"]);
                r.Data["error_type"]=e.GetType().Name;
                r.Data["hresult"]="0x"+e.HResult.ToString("X8",CultureInfo.InvariantCulture);
                r.Result("failed","SOLIDWORKS 执行失败（"+phase+"）。"+e.Message);
            }
            if(code!=0 && code!=10 && (bool)r.Data["new_document"])
                r.Warn("建模中止。若临时零件仍在窗口中，请人工检查，未将它认定为合格成品。");
            string json=new JavaScriptSerializer {MaxJsonLength=2097152}.Serialize(r.Data);
            try {
                if(reportPath!=null) {
                    using(var file=new FileStream(reportPath,FileMode.CreateNew,FileAccess.Write,FileShare.Read))
                    using(var writer=new StreamWriter(file,new UTF8Encoding(false))) writer.Write(json);
                }
            } catch(Exception e) {
                Console.Error.WriteLine("无法新建 JSON 报告："+e.Message);
                return 4;
            }
            Console.WriteLine(json);
            return code;
        }
        [STAThread]
        public static int Main(string[] args) {
            return Run(args,Attach,Confirm,SwConstants.Lookup,false);
        }
    }
}
