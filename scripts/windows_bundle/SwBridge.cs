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

    // Local patch: late-bound COM proxy.
    // The C# DLR binder asks a raw SolidWorks __ComObject for ITypeInfo and fails with
    // TYPE_E_ELEMENTNOTFOUND (0x8002802B) on every dynamic member access, although the
    // type library lookup itself works. Reflection InvokeMember uses IDispatch
    // GetIDsOfNames/Invoke directly and works for both methods and properties.
    internal sealed class RefInt { internal int Value; internal RefInt(int value) { Value = value; } }
    internal sealed class RefBool { internal bool Value; internal RefBool(bool value) { Value = value; } }
    internal sealed class RefDouble { internal double Value; internal RefDouble(double value) { Value = value; } }
    internal sealed class DispatchNull { }

    [ComImport, Guid("00020400-0000-0000-C000-000000000046"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IDispatchNative {
        [PreserveSig] int GetTypeInfoCount(out uint pctinfo);
        [PreserveSig] int GetTypeInfo(uint iTInfo, uint lcid, out IntPtr ppTInfo);
        [PreserveSig] int GetIDsOfNames(ref Guid riid, [MarshalAs(UnmanagedType.LPArray, ArraySubType=UnmanagedType.LPWStr)] string[] rgszNames, uint cNames, uint lcid, [Out, MarshalAs(UnmanagedType.LPArray)] int[] rgDispId);
        [PreserveSig] int Invoke(int dispIdMember, ref Guid riid, uint lcid, ushort wFlags, IntPtr pDispParams, IntPtr pVarResult, IntPtr pExcepInfo, out uint puArgErr);
    }
    [StructLayout(LayoutKind.Sequential)]
    internal struct NativeDispParams {
        internal IntPtr rgvarg;
        internal IntPtr rgdispidNamedArgs;
        internal uint cArgs;
        internal uint cNamedArgs;
    }

    internal sealed class ComProxy : DynamicObject {
        internal readonly object Target;
        internal ComProxy(object target) { Target = target; }

        // Plain .NET stand-ins used by tests (and any non-COM object) go through normal reflection.
        static object InvokeNet(object target, string name, object[] args) {
            int n = args == null ? 0 : args.Length;
            object[] plain = new object[n];
            for (int i = 0; i < n; i++) {
                object a = args[i];
                if (a is RefInt) plain[i] = ((RefInt)a).Value;
                else if (a is RefBool) plain[i] = ((RefBool)a).Value;
                else if (a is RefDouble) plain[i] = ((RefDouble)a).Value;
                else if (a is DispatchNull) plain[i] = null;
                else plain[i] = Unwrap(a);
            }
            object result;
            try {
                result = target.GetType().InvokeMember(name, BindingFlags.InvokeMethod, null, target, plain);
            } catch (TargetInvocationException e) {
                if (e.InnerException != null) throw e.InnerException;
                throw;
            }
            for (int i = 0; i < n; i++) {
                object a = args[i];
                if (a is RefInt) ((RefInt)a).Value = Convert.ToInt32(plain[i], CultureInfo.InvariantCulture);
                else if (a is RefBool) ((RefBool)a).Value = Convert.ToBoolean(plain[i], CultureInfo.InvariantCulture);
                else if (a is RefDouble) ((RefDouble)a).Value = Convert.ToDouble(plain[i], CultureInfo.InvariantCulture);
            }
            return Wrap(result);
        }

        // Local patch: invoke through IDispatch with explicit VARIANT types so [out]/[in,out]
        // parameters (VT_PTR to VT_I4/VT_BOOL/VT_R8) and typed null dispatch arguments work.
        internal static object InvokeTyped(object target, string name, params object[] args) {
            object raw = Unwrap(target);
            if (!Marshal.IsComObject(raw)) return InvokeNet(raw, name, args);
            IDispatchNative disp = (IDispatchNative)raw;
            Guid iid = Guid.Empty;
            int[] ids = new int[1];
            int hr = disp.GetIDsOfNames(ref iid, new string[] { name }, 1, 0, ids);
            if (hr != 0) throw new COMException("IDispatch.GetIDsOfNames failed for " + name, hr);
            int n = args == null ? 0 : args.Length;
            IntPtr variantBlock = Marshal.AllocHGlobal(Math.Max(1, n) * 24);
            byte[] zeros = new byte[Math.Max(1, n) * 24];
            Marshal.Copy(zeros, 0, variantBlock, zeros.Length);
            var cleanups = new List<Action>();
            var outSlots = new List<KeyValuePair<object, IntPtr>>();
            IntPtr resultPtr = Marshal.AllocHGlobal(24);
            Marshal.Copy(new byte[24], 0, resultPtr, 24);
            IntPtr excepPtr = Marshal.AllocHGlobal(Marshal.SizeOf(typeof(CT.EXCEPINFO)));
            Marshal.StructureToPtr(new CT.EXCEPINFO(), excepPtr, false);
            IntPtr paramsPtr = Marshal.AllocHGlobal(Marshal.SizeOf(typeof(NativeDispParams)));
            try {
                // IDispatch DISPPARAMS arguments are in reverse order.
                for (int i = 0; i < n; i++) {
                    IntPtr p = IntPtr.Add(variantBlock, (n - 1 - i) * 24);
                    object a = args[i];
                    if (a == null) {
                        Marshal.WriteInt16(p, 0, 0); // VT_EMPTY
                    } else if (a is DispatchNull) {
                        Marshal.WriteInt16(p, 0, 9); // VT_DISPATCH, null pointer
                        Marshal.WriteIntPtr(p, 8, IntPtr.Zero);
                    } else if (a is RefInt) {
                        IntPtr mem = Marshal.AllocHGlobal(4); Marshal.WriteInt32(mem, ((RefInt)a).Value);
                        cleanups.Add(() => { Marshal.FreeHGlobal(mem); });
                        Marshal.WriteInt16(p, 0, (short)(0x4000 | 3)); // VT_BYREF|VT_I4
                        Marshal.WriteIntPtr(p, 8, mem);
                        outSlots.Add(new KeyValuePair<object, IntPtr>(a, mem));
                    } else if (a is RefBool) {
                        IntPtr mem = Marshal.AllocHGlobal(2); Marshal.WriteInt16(mem, (short)(((RefBool)a).Value ? -1 : 0));
                        cleanups.Add(() => { Marshal.FreeHGlobal(mem); });
                        Marshal.WriteInt16(p, 0, (short)(0x4000 | 11)); // VT_BYREF|VT_BOOL
                        Marshal.WriteIntPtr(p, 8, mem);
                        outSlots.Add(new KeyValuePair<object, IntPtr>(a, mem));
                    } else if (a is RefDouble) {
                        IntPtr mem = Marshal.AllocHGlobal(8); Marshal.WriteInt64(mem, BitConverter.DoubleToInt64Bits(((RefDouble)a).Value));
                        cleanups.Add(() => { Marshal.FreeHGlobal(mem); });
                        Marshal.WriteInt16(p, 0, (short)(0x4000 | 5)); // VT_BYREF|VT_R8
                        Marshal.WriteIntPtr(p, 8, mem);
                        outSlots.Add(new KeyValuePair<object, IntPtr>(a, mem));
                    } else if (a is string) {
                        IntPtr bstr = Marshal.StringToBSTR((string)a);
                        cleanups.Add(() => { Marshal.FreeBSTR(bstr); });
                        Marshal.WriteInt16(p, 0, 8); // VT_BSTR
                        Marshal.WriteIntPtr(p, 8, bstr);
                    } else if (a is bool) {
                        Marshal.WriteInt16(p, 0, 11); // VT_BOOL
                        Marshal.WriteInt16(p, 8, (short)((bool)a ? -1 : 0));
                    } else if (a is int) {
                        Marshal.WriteInt16(p, 0, 3); // VT_I4
                        Marshal.WriteInt32(p, 8, (int)a);
                    } else if (a is short) {
                        Marshal.WriteInt16(p, 0, 2); // VT_I2
                        Marshal.WriteInt16(p, 8, (short)a);
                    } else if (a is double) {
                        Marshal.WriteInt16(p, 0, 5); // VT_R8
                        Marshal.WriteInt64(p, 8, BitConverter.DoubleToInt64Bits((double)a));
                    } else if (Marshal.IsComObject(a)) {
                        IntPtr pd = IntPtr.Zero;
                        try { pd = Marshal.GetIDispatchForObject(a); } catch { }
                        if (pd != IntPtr.Zero) {
                            cleanups.Add(() => { Marshal.Release(pd); });
                            Marshal.WriteInt16(p, 0, 9); // VT_DISPATCH
                            Marshal.WriteIntPtr(p, 8, pd);
                        } else {
                            IntPtr pu = Marshal.GetIUnknownForObject(a);
                            cleanups.Add(() => { Marshal.Release(pu); });
                            Marshal.WriteInt16(p, 0, 13); // VT_UNKNOWN
                            Marshal.WriteIntPtr(p, 8, pu);
                        }
                    } else {
                        throw new InvalidOperationException("Unsupported IDispatch argument type: " + a.GetType().FullName);
                    }
                }
                NativeDispParams dp = new NativeDispParams();
                dp.rgvarg = variantBlock;
                dp.cArgs = (uint)n;
                Marshal.StructureToPtr(dp, paramsPtr, false);
                Guid iid2 = Guid.Empty;
                uint argErr;
                hr = disp.Invoke(ids[0], ref iid2, 0, 1, paramsPtr, resultPtr, excepPtr, out argErr);
                if (hr != 0) {
                    string message = null;
                    try {
                        var ex = (CT.EXCEPINFO)Marshal.PtrToStructure(excepPtr, typeof(CT.EXCEPINFO));
                        if (ex.bstrDescription != null) message = ex.bstrDescription;
                    } catch { }
                    throw new COMException(message ?? ("SOLIDWORKS IDispatch.Invoke failed: " + name), hr);
                }
                for (int k = 0; k < outSlots.Count; k++) {
                    object slot = outSlots[k].Key; IntPtr mem = outSlots[k].Value;
                    if (slot is RefInt) ((RefInt)slot).Value = Marshal.ReadInt32(mem);
                    else if (slot is RefBool) ((RefBool)slot).Value = Marshal.ReadInt16(mem) != 0;
                    else if (slot is RefDouble) ((RefDouble)slot).Value = BitConverter.Int64BitsToDouble(Marshal.ReadInt64(mem));
                }
                short vt = Marshal.ReadInt16(resultPtr, 0);
                IntPtr val = Marshal.ReadIntPtr(resultPtr, 8);
                if (vt == 0 || vt == 1) return null;
                if (vt == 3) return Marshal.ReadInt32(resultPtr, 8);
                if (vt == 2) return Marshal.ReadInt16(resultPtr, 8);
                if (vt == 11) return Marshal.ReadInt16(resultPtr, 8) != 0;
                if (vt == 5) return BitConverter.Int64BitsToDouble(Marshal.ReadInt64(resultPtr, 8));
                if (vt == 8) { string s = Marshal.PtrToStringBSTR(val); Marshal.FreeBSTR(val); return s; }
                if (vt == 9 || vt == 13) {
                    if (val == IntPtr.Zero) return null;
                    object o = Marshal.GetObjectForIUnknown(val);
                    Marshal.Release(val);
                    return Wrap(o);
                }
                throw new InvalidOperationException("Unsupported IDispatch result VARIANT type " + vt + " for " + name);
            } finally {
                foreach (var c in cleanups) { try { c(); } catch { } }
                Marshal.FreeHGlobal(paramsPtr);
                Marshal.FreeHGlobal(excepPtr);
                Marshal.FreeHGlobal(resultPtr);
                Marshal.FreeHGlobal(variantBlock);
            }
        }

        static bool IsDispatchMissing(COMException e) {
            uint hr = (uint)e.HResult;
            return hr == 0x80020003u || hr == 0x80020006u || hr == 0x8002802Bu;
        }
        internal static object Wrap(object value) {
            if (value == null) return null;
            if (value is ComProxy) return value;
            if (Marshal.IsComObject(value)) return new ComProxy(value);
            Array arr = value as Array;
            if (arr != null && arr.Rank == 1) {
                Type et = arr.GetType().GetElementType();
                if (!et.IsValueType && et != typeof(string) && et != typeof(decimal) && et != typeof(DateTime)) {
                    object[] wrapped = new object[arr.Length];
                    for (int i = 0; i < arr.Length; i++) wrapped[i] = Wrap(arr.GetValue(i));
                    return wrapped;
                }
            }
            return value;
        }
        internal static object Unwrap(object value) {
            ComProxy p = value as ComProxy;
            if (p != null) return p.Target;
            object[] arr = value as object[];
            if (arr != null) {
                bool hasProxy = false;
                for (int i = 0; i < arr.Length; i++) if (arr[i] is ComProxy) { hasProxy = true; break; }
                if (hasProxy) {
                    object[] unwrapped = new object[arr.Length];
                    for (int i = 0; i < arr.Length; i++) unwrapped[i] = Unwrap(arr[i]);
                    return unwrapped;
                }
            }
            return value;
        }
        static object[] UnwrapArgs(object[] args) {
            if (args == null) return null;
            object[] result = new object[args.Length];
            for (int i = 0; i < args.Length; i++) result[i] = Unwrap(args[i]);
            return result;
        }
        static object InvokeOn(object target, string name, BindingFlags flags, object[] args) {
            try {
                return target.GetType().InvokeMember(name, flags, null, target, args);
            } catch (TargetInvocationException e) {
                if (e.InnerException != null) throw e.InnerException;
                throw;
            }
        }
        public override bool TryGetMember(GetMemberBinder binder, out object result) {
            try {
                result = Wrap(InvokeOn(Target, binder.Name, BindingFlags.GetProperty, null));
                return true;
            } catch (COMException e) {
                if (!IsDispatchMissing(e)) throw;
                result = Wrap(InvokeOn(Target, binder.Name, BindingFlags.InvokeMethod, new object[0]));
                return true;
            }
        }
        public override bool TrySetMember(SetMemberBinder binder, object value) {
            InvokeOn(Target, binder.Name, BindingFlags.SetProperty, new object[] { Unwrap(value) });
            return true;
        }
        public override bool TryInvokeMember(InvokeMemberBinder binder, object[] args, out object result) {
            object[] callArgs = UnwrapArgs(args);
            try {
                object value = InvokeOn(Target, binder.Name, BindingFlags.InvokeMethod, callArgs);
                if (callArgs != null && args != null) {
                    for (int i = 0; i < args.Length; i++) args[i] = callArgs[i];
                }
                result = Wrap(value);
                return true;
            } catch (COMException e) {
                if ((args == null || args.Length == 0) && IsDispatchMissing(e)) {
                    result = Wrap(InvokeOn(Target, binder.Name, BindingFlags.GetProperty, null));
                    return true;
                }
                throw;
            }
        }
        public override bool TryGetIndex(GetIndexBinder binder, object[] indexes, out object result) {
            result = Wrap(InvokeOn(Target, "Item", BindingFlags.GetProperty, UnwrapArgs(indexes)));
            return true;
        }
        public override bool TrySetIndex(SetIndexBinder binder, object[] indexes, object value) {
            object[] all = new object[indexes.Length + 1];
            for (int i = 0; i < indexes.Length; i++) all[i] = Unwrap(indexes[i]);
            all[indexes.Length] = Unwrap(value);
            InvokeOn(Target, "Item", BindingFlags.SetProperty, all);
            return true;
        }
        public override string ToString() { return Target.ToString(); }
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
            Plan.Require(!(bool)f.IsSuppressed(),"原生特征被压缩："+(string)f.Name);
            bool warning=false;
            RefBool warningRef=new RefBool(false);
            int code=(int)ComProxy.InvokeTyped((object)f,"GetErrorCode2",warningRef);
            warning=warningRef.Value;
            if(code!=0) {
                string message=(string)f.Name+" 的 SOLIDWORKS 特征状态码为 "+code+"。";
                if(warning) r.Warn(message); else throw new BridgeError(message);
            }
        }
        void Rebuild() {
            Guard();
            Plan.Require((bool)doc.EditRebuild3(),"活动零件重建失败。");
        }
        static object SupportFace(dynamic body,double z) {
            foreach(dynamic f in Objects((object)body.GetFaces())) {
                dynamic surface=f.GetSurface();
                if(surface==null || !(bool)surface.IsPlane()) continue;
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
            if(face!=null) {
                object selData=MakeSelectData();
                Plan.Require((bool)face.Select4(false,selData),"无法选择承载顶面。");
            }
            else Plan.Require((bool)((dynamic)front).Select2(false,0),"无法选择初始 XY 基准面。");
            doc.SketchManager.InsertSketch(true);
            dynamic sk=doc.SketchManager.ActiveSketch;
            Plan.Require(sk!=null,"未能创建原生二维草图。");
            XY xy=new XY((object)app.GetMathUtility(),(object)sk,face==null?0.0:s.Z);
            s.Reversed=s.Boss ? !xy.Positive : (s.Through ? xy.Positive : !xy.Positive);
            return xy;
        }
        object MakeSelectData() {
            // SolidWorks Select4 rejects a null SelectData through IDispatch; the offline test
            // stand-ins are plain .NET classes without SelectionManager and accept null.
            object raw=ComProxy.Unwrap((object)doc);
            if(!Marshal.IsComObject(raw)) return null;
            return (object)doc.SelectionManager.CreateSelectData();
        }
        void Select(object item,bool append) {
            object selData=MakeSelectData();
            Plan.Require(item!=null && (bool)((dynamic)item).Select4(append,selData),"未能选取草图实体。");
        }
        void Relation(string type,params object[] selection) {
            Guard();
            doc.ClearSelection2(true);
            for(int i=0;i<selection.Length;i++) Select(selection[i],i!=0);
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
        static bool BoolValue(object value) {
            if(value is bool) return (bool)value;
            if(value is int) return (int)value!=0;
            if(value is short) return (short)value!=0;
            return Convert.ToBoolean(value,CultureInfo.InvariantCulture);
        }
        static void CheckDimension(dynamic target, double mm, string label) {
            Plan.Require(target!=null && Near(Mm((object)target),mm),"尺寸回读不符："+label);
            Plan.Require(!BoolValue((object)target.ReadOnly) && (int)target.DrivenState==2,"尺寸不是可改的驱动尺寸："+label);
        }
        void WithSilentDimensions(Action create) {
            Guard();
            bool original=(bool)app.GetUserPreferenceToggle(dimPreference);
            J audit=new J{{"name","swInputDimValOnCreate"},{"original",original},{"changed",false},{"restored",false}};
            report.Preferences.Add(audit);
            try {
                if(original) {
                    // This is the one documented application toggle to suppress an input dialog.
                    // Keep the scope limited to the actual dimension calls, never rebuilding or saving.
                    app.SetUserPreferenceToggle(dimPreference,false);
                    audit["changed"]=true;
                    Plan.Require(!(bool)app.GetUserPreferenceToggle(dimPreference),"无法切换到无输入框的标注模式。");
                }
                create();
            } finally {
                if(original) {
                    for(int i=0;i<3;i++) {
                        try {
                            app.SetUserPreferenceToggle(dimPreference,original);
                            if((bool)app.GetUserPreferenceToggle(dimPreference)==original) { audit["restored"]=true; break; }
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
                    int error=-1;
                    RefInt addDimError=new RefInt(-1);
                    dynamic display=ComProxy.InvokeTyped((object)doc.Extension,"AddSpecificDimension",req.X,req.Y,0.0,req.Kind,addDimError);
                    error=addDimError.Value;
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
            bool initial=(bool)sk.AddToDB;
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
            doc.ClearSelection2(true);
            sk.InsertSketch(true);
            Plan.Require(sk.ActiveSketch==null,"无法退出原生草图。");
            List<object> found=Top().Where(f=>!oldNames.Contains(ObjectName(f)) && Kind(f)=="ProfileFeature").ToList();
            Plan.Require(found.Count==1,"未能唯一识别新建的二维草图。");
            NameFeature(found[0],s.Sketch);
            doc.ClearSelection2(true);
            Plan.Require((bool)((dynamic)found[0]).Select2(false,0),"未能选择已创建的草图。");
            return found[0];
        }
        object Extrusion(Step s) {
            report.Phase("feature",s);
            Guard();
            int start=s.UsedOffset?3:0;
            double z=s.UsedOffset?s.Z/1000:0;
            double depth=s.Depth/1000;
            dynamic fm=doc.FeatureManager;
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
        List<J> CheckParameters(Step s) {
            var checkedDims=new List<J>();
            foreach(Parameter p in s.Parameters) {
                dynamic d=doc.Parameter(p.Key);
                CheckDimension((object)d,p.Millimeters,p.Key);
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
                double sign=n<3?-1:1, x=0,y=0,z=0;
                RefDouble rx=new RefDouble(0),ry=new RefDouble(0),rz=new RefDouble(0);
                bool ok=(bool)ComProxy.InvokeTyped((object)body,"GetExtremePoint",n%3==0?sign:0.0,n%3==1?sign:0.0,n%3==2?sign:0.0,rx,ry,rz);
                x=rx.Value; y=ry.Value; z=rz.Value;
                Plan.Require(ok,"无法确定原生实体的几何极点。");
                b[n]=(n%3==0?x:n%3==1?y:z)*1000;
            }
            return b;
        }
        static void PartFile(string file) {
            byte[] signature={0xd0,0xcf,0x11,0xe0,0xa1,0xb1,0x1a,0xe1}; // legacy OLE2, pre-2015
            byte[] marker={0x14,0x00,0x06,0x00,0x08,0x00}; // modern SOLIDWORKS block container, 2015+
            Plan.Require(File.Exists(file) && (File.GetAttributes(file)&FileAttributes.ReparsePoint)==0,"未生成本地零件文件。");
            using(var stream=new FileStream(file,FileMode.Open,FileAccess.Read,FileShare.ReadWrite|FileShare.Delete)) {
                Plan.Require(stream.Length>=512,"零件文件不完整，或不是原生SOLIDWORKS文档。");
                byte[] head=new byte[64];
                int read=0; while(read<head.Length) { int n=stream.Read(head,read,head.Length-read); if(n<=0) break; read+=n; }
                bool legacy=read>=8 && signature.All(b=>true) && Enumerable.Range(0,8).All(i=>head[i]==signature[i]);
                bool modern=read>=8 && head[4]==0 && head[5]==0 && head[6]==0 && head[7]==4;
                if(modern) {
                    bool found=false;
                    for(int i=0;i+marker.Length<=read;i++) {
                        bool same=true;
                        for(int j=0;j<marker.Length;j++) if(head[i+j]!=marker[j]) { same=false; break; }
                        if(same) { found=true; break; }
                    }
                    modern=found;
                }
                Plan.Require(legacy||modern,"零件文件不完整，或不是原生SOLIDWORKS文档。");
            }
        }
        static string Fingerprint(string file) {
            using(var stream=new FileStream(file,FileMode.Open,FileAccess.Read,FileShare.ReadWrite|FileShare.Delete))
            using(var sha=System.Security.Cryptography.SHA256.Create())
                return BitConverter.ToString(sha.ComputeHash(stream)).Replace("-","").ToLowerInvariant();
        }
        void NewPart() {
            report.Phase("new_document");
            string template=(string)app.GetUserPreferenceStringValue(partTemplatePreference);
            Plan.Require(!String.IsNullOrWhiteSpace(template) && Path.IsPathRooted(template) &&
                String.Equals(Path.GetExtension(template),".prtdot",StringComparison.OrdinalIgnoreCase) && File.Exists(template),
                "未找到 SOLIDWORKS 默认零件模板。请在软件中指定可用的零件模板后重试。");
            originals.AddRange(Objects((object)app.GetDocuments()));
            object previous=app.ActiveDoc;
            if(previous!=null) originals.Add(previous);
            doc=app.NewDocument(template,0,0.0,0.0);
            Plan.Require(doc!=null,"无法从默认零件模板新建零件。");
            Guard();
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
            int error=0,warning=0;
            bool ok;
            RefInt saveError=new RefInt(0),saveWarning=new RefInt(0);
            DispatchNull noData=new DispatchNull();
            if(modern) ok=(bool)ComProxy.InvokeTyped((object)doc.Extension,"SaveAs3",path,0,1,noData,noData,saveError,saveWarning);
            else ok=(bool)ComProxy.InvokeTyped((object)doc.Extension,"SaveAs",path,0,1,noData,saveError,saveWarning);
            error=saveError.Value; warning=saveWarning.Value;
            report.Data["save_errors"]=error; report.Data["save_warnings"]=warning;
            if(warning!=0) report.Warn("保存时 SOLIDWORKS 返回警告位掩码 "+warning+"。");
            Plan.Require(ok && error==0,"零件保存失败，SOLIDWORKS 错误位掩码 "+error+"。");
            currentPath=path;
            Guard();
            Plan.Require(!(bool)doc.GetSaveFlag(),"SOLIDWORKS 报告保存后仍有未保存的修改。");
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
            foreach(dynamic other in Objects((object)app.GetDocuments())) {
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
            int error=0,warning=0;
            currentPath=path;
            RefInt openError=new RefInt(0),openWarning=new RefInt(0);
            doc=ComProxy.InvokeTyped((object)app,"OpenDoc6",path,1,1,"",openError,openWarning);
            error=openError.Value; warning=openWarning.Value;
            report.Data["open_errors"]=error; report.Data["open_warnings"]=warning;
            if(warning!=0) report.Warn("重开时 SOLIDWORKS 返回警告位掩码 "+warning+"。");
            Plan.Require(doc!=null && error==0 && EqualPath((string)doc.GetPathName(),path),
                "无法重开本次保存的零件，SOLIDWORKS 错误位掩码 "+error+"。");
            Plan.Require(!originals.Any(o=>Same(o,(object)doc)),"重开时解析到已有文档，操作终止。");
            if(!Same((object)doc,(object)app.ActiveDoc)) {
                RefInt activateRef=new RefInt(0);
                object actual=ComProxy.InvokeTyped((object)app,"ActivateDoc3",Path.GetFileName(path),false,1,activateRef);
                int activateError=activateRef.Value;
                Plan.Require(Same(actual,(object)doc) && activateError==0,"无法激活新零件。");
            }
            Guard();
            Plan.Require(!(bool)doc.IsOpenedReadOnly(),"重新打开的零件为只读，不能确认尺寸可编辑。");
            Rebuild();
        }
        // A volume change alone does not establish that the paired sketches
        // followed the new support height or remained coaxial. Inspect both
        // sides on the staging copy before restoring its original dimension.
        int ProbePairs(Step first,double delta) {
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
                    CheckParameters(s);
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
            report.Data["sha256"]=hash;
            report.Data["filename"]=Path.GetFileName(output);
            report.Phase("complete");
        }
    }

    internal sealed class Report {
        internal readonly List<J> Steps=new List<J>(), Checks=new List<J>(), Preferences=new List<J>();
        internal readonly List<string> Warnings=new List<string>();
        internal readonly J Data;
        internal Report() {
            Data=new J {{"status","failed"},{"message","未完成原生验证。"},{"phase","validation"},
                {"attached",false},{"new_document",false},{"saved",false},{"reopened",false},
                {"features_verified",false},{"sketches_verified",false},{"dimensions_verified",false},
                {"volume_verified",false},{"edit_probe_verified",false},{"steps",Steps},{"readback",Checks},
                {"warnings",Warnings},{"preferences",Preferences}};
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
                "将对新零件试改厚度并恢复，验证后保留成品窗口。\r\n\r\n是否继续？";
            return MessageBox.Show(message,"确认在 SOLIDWORKS 中建模",MessageBoxButtons.YesNo,
                MessageBoxIcon.Question,MessageBoxDefaultButton.Button2,MessageBoxOptions.DefaultDesktopOnly)==DialogResult.Yes;
        }
        static object Attach() {
            try {
                object application=Marshal.GetActiveObject("SldWorks.Application");
                if(application==null) throw new BridgeError("没有可连接的 SOLIDWORKS 经典桌面会话。","unavailable");
                return ComProxy.Wrap(application);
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
                Plan.Require(args.Length==3 || (args.Length==4 && args[3]=="--confirm"),
                    "用法：sw-bridge.exe plan.json NEWFOLDER\\part.SLDPRT report.json [--confirm]");
                reportPath=LocalPath(args[2],".json");
                Plan.Require(!File.Exists(reportPath),"已有报告不能覆盖。");
                string source=LocalPath(args[0],".json");
                string output=LocalPath(args[1],".SLDPRT");
                Plan.Require(!File.Exists(output) && !Directory.Exists(output),"目标零件已存在，拒绝覆盖。");
                Plan plan=Plan.Read(source);
                r.Data["plan_name"]=plan.Name;
                r.Data["plan_sha256"]=plan.SourceSha256;
                r.Data["planned_features"]=plan.Steps.Count;
                if(args.Length==4) {
                    r.Phase("confirm");
                    if(!confirm(plan,output)) throw new BridgeError("用户已取消，未连接或更改 SOLIDWORKS。","cancelled");
                }
                using(var mutex=new System.Threading.Mutex(false,@"Local\CadSkill.SolidWorks.Native."+ (simulation?"Test":"Live"))) {
                    bool held=false;
                    try {
                        try { held=mutex.WaitOne(0); } catch(System.Threading.AbandonedMutexException) { held=true; }
                        Plan.Require(held,"同一桌面会话已有原生建模任务。");
                        r.Phase("attach");
                        object app=attach();
                        if(app==null) throw new BridgeError("没有活动的 SOLIDWORKS 会话。","unavailable");
                        r.Data["attached"]=true;
                        r.Phase("preflight");
                        if(!(bool)((dynamic)app).UserControl || !(bool)((dynamic)app).Visible)
                            throw new BridgeError("当前会话未由用户控制，或不在可见桌面。请手动打开经典桌面版 SOLIDWORKS。","unavailable");
                        int[] v=Version(app,r);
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
