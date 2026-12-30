// x64 .NET Framework only. Test-local IDispatch vtable, no registration, ROT, or CAD.
// This is a native ABI test of the CLR COM boundary, not SOLIDWORKS verification.
using System;
using System.Runtime.InteropServices;
using System.Threading;
using System.Linq;
using M = System.Runtime.InteropServices.Marshal;

namespace CadSkill.Native {
    internal sealed partial class SwBuild {
        internal static bool TestIdentity(object a,object b) {return Same(a,b);}
        internal static void TestDriving(object d) {CheckDimension(d,12,"flange");}
        internal static double[] TestBounds(object b) {return Bounds(b);}
        internal static void TestHealth(object f,Report r) {FeatureHealth(f,r);}
        internal static void TestPart(object application,object document,Report report) {
            var build=new SwBuild(application,null,report,0,0,true);
            build.doc=document;
            build.CheckPartType();
        }
    }
    internal static class DispatchTests {
        // Only the CLR talks to this object via IUnknown and IDispatch.
        // GetTypeInfo fails as on the affected automation session, but names are usable.
        sealed class Server : IDisposable {
            delegate int Query(IntPtr self,ref Guid iid,out IntPtr result);
            delegate int Count(IntPtr self);
            delegate int TypeCount(IntPtr self,out int count);
            delegate int TypeInfo(IntPtr self,uint index,uint lcid,out IntPtr info);
            delegate int Names(IntPtr self,ref Guid iid,IntPtr names,int count,uint lcid,IntPtr ids);
            delegate int Call(IntPtr self,int id,ref Guid iid,uint lcid,ushort flags,IntPtr dp,IntPtr result,IntPtr ex,IntPtr arg);
            readonly Delegate[] callbacks;
            readonly IntPtr ptr;
            int refs=1;
            internal readonly object Raw;
            internal int InfoRequests;
            internal int RejectedCalls;
            internal int WrongKind;
            internal Server Child;
            internal string Failure;
            internal int ReadOnly;
            internal int DocumentType=1;
            internal bool OmitZ;
            internal bool Warning=true;
            string name="法兰";
            static readonly string[] Members={"UserControl","RevisionNumber","Name","ActiveDoc",
                "GetDocuments","GetSystemValue3","ReadOnly","DrivenState","IsSuppressed","GetErrorCode2",
                "GetExtremePoint","SaveAs3","OpenDoc6","Select4","FailCall","FailWithDescription","Flip","GetType",
                "ActivateDoc3","AddSpecificDimension","SaveAs","AddRelation","InspectValues"};
            [DllImport("oleaut32.dll",ExactSpelling=true)]
            static extern int SafeArrayGetVartype(IntPtr array,out ushort type);
            internal Server() {
                callbacks=new Delegate[]{new Query(QueryInterface),new Count(AddRef),new Count(Release),
                    new TypeCount(GetTypeInfoCount),new TypeInfo(GetTypeInfo),new Names(GetIDsOfNames),new Call(Invoke)};
                ptr=M.AllocHGlobal((1+callbacks.Length)*IntPtr.Size);
                M.WriteIntPtr(ptr,IntPtr.Add(ptr,IntPtr.Size));
                for(int i=0;i<callbacks.Length;i++)
                    M.WriteIntPtr(ptr,(1+i)*IntPtr.Size,M.GetFunctionPointerForDelegate(callbacks[i]));
                Raw=M.GetObjectForIUnknown(ptr);
                Need(M.IsComObject(Raw),"Expected a real RCW");
            }
            int QueryInterface(IntPtr self,ref Guid iid,out IntPtr result) {
                if(iid==new Guid("00000000-0000-0000-C000-000000000046") || iid==new Guid("00020400-0000-0000-C000-000000000046")) {
                    result=self; AddRef(self); return 0;
                }
                result=IntPtr.Zero;
                return unchecked((int)0x80004002);
            }
            int AddRef(IntPtr self) {return Interlocked.Increment(ref refs);}
            int Release(IntPtr self) {return Interlocked.Decrement(ref refs);}
            int GetTypeInfoCount(IntPtr self,out int count) {count=1;return 0;}
            int GetTypeInfo(IntPtr self,uint index,uint lcid,out IntPtr info) {
                InfoRequests++;info=IntPtr.Zero;return unchecked((int)0x8002802b);
            }
            int GetIDsOfNames(IntPtr self,ref Guid iid,IntPtr names,int count,uint lcid,IntPtr ids) {
                if(iid!=Guid.Empty || count!=1 || names==IntPtr.Zero || ids==IntPtr.Zero) return unchecked((int)0x80020006);
                int id=Array.IndexOf(Members,M.PtrToStringUni(M.ReadIntPtr(names)));
                if(id<0)return unchecked((int)0x80020006);
                M.WriteInt32(ids,100+id);
                return 0;
            }
            // DISPPARAMS and VARIANTARG layouts on Windows x64. The wire order is reversed.
            static IntPtr Arg(IntPtr dp,int i,int type) {
                int n=M.ReadInt32(dp,16);
                Need(i>=0 && i<n,"Argument count");
                IntPtr start=M.ReadIntPtr(dp);
                Need(start!=IntPtr.Zero,"No VARIANTs");
                IntPtr slot=IntPtr.Add(start,24*(n-1-i));
                int vt=M.ReadInt16(slot);
                Need(vt==type,"Arg "+i+" expected VT 0x"+type.ToString("X")+" got 0x"+vt.ToString("X"));
                IntPtr address=IntPtr.Add(slot,8);
                if((type&0x4000)==0) return address;
                IntPtr reference=M.ReadIntPtr(address);
                Need(reference!=IntPtr.Zero,"Null BYREF");
                return reference;
            }
            static string TextAt(IntPtr dp,int i) {return M.PtrToStringBSTR(M.ReadIntPtr(Arg(dp,i,8)));}
            // Check both the outer VARIANT and SAFEARRAY descriptor, then decode
            // through the Automation marshaller to validate identity and order.
            static Array ReadArray(IntPtr dp,int elementType) {
                IntPtr value=Arg(dp,0,0x2000|elementType);
                IntPtr array=M.ReadIntPtr(value);
                ushort actual;
                Need(array!=IntPtr.Zero && SafeArrayGetVartype(array,out actual)==0 &&
                    actual==elementType,"wrong SAFEARRAY element type");
                Array values=M.GetObjectForNativeVariant(IntPtr.Subtract(value,8)) as Array;
                Need(values!=null && values.Rank==1,"missing array");
                return values;
            }
            static void Dispatch(IntPtr result,Server target) {
                M.WriteInt16(result,9);
                M.WriteIntPtr(result,8,target.ptr);
                target.AddRef(target.ptr);
            }
            int Invoke(IntPtr self,int id,ref Guid iid,uint lcid,ushort flags,IntPtr dp,IntPtr result,IntPtr ex,IntPtr arg) {
                // No managed exception may escape a callback to the CLR.
                if(id<100 || id>=100+Members.Length || dp==IntPtr.Zero) return unchecked((int)0x80020003);
                try {
                    Need(iid==Guid.Empty,"non-empty IID");
                    int n=M.ReadInt32(dp,16), named=M.ReadInt32(dp,20);
                    string member=Members[id-100];
                    if((flags==4 || flags==12) && member=="Name") {
                        IntPtr key=M.ReadIntPtr(dp,8);
                        Need(n==1 && named==1 && key!=IntPtr.Zero && M.ReadInt32(key)==-3,"DISPID_PROPERTYPUT");
                        name=TextAt(dp,0);return 0;
                    }
                    Need(named==0 && result!=IntPtr.Zero,"unexpected invocation");
                    switch(member) {
                    case "UserControl":
                        if(flags==1) {WrongKind++;return unchecked((int)0x80020003);}
                        Need(flags==2 && n==0,"property get"); M.GetNativeVariantForObject(true,result);break;
                    case "RevisionNumber":
                        if(flags==2) {WrongKind++;return unchecked((int)0x80020003);}
                        Need(flags==1 && n==0,"method"); M.GetNativeVariantForObject("34.4.1",result);break;
                    case "GetType": Need(flags==1 && n==0,"GetType"); M.GetNativeVariantForObject(DocumentType,result);break;
                    case "Name": M.GetNativeVariantForObject(name,result);break;
                    case "ActiveDoc": Dispatch(result,Child);break;
                    case "GetDocuments": M.GetNativeVariantForObject(new object[]{Child.Raw},result);break;
                    case "GetSystemValue3": M.GetNativeVariantForObject(new double[]{0.012},result);break;
                    case "ReadOnly": M.GetNativeVariantForObject(ReadOnly,result);break;
                    case "DrivenState": M.GetNativeVariantForObject(2,result);break;
                    case "IsSuppressed": M.GetNativeVariantForObject(false,result);break;
                    case "GetErrorCode2":
                        Need(n==1 && M.ReadInt16(Arg(dp,0,0x400b))==0,"VT_BYREF bool input");
                        M.WriteInt16(Arg(dp,0,0x400b),Warning?(short)-1:(short)0);M.GetNativeVariantForObject(123,result);break;
                    case "GetExtremePoint":
                        Need(n==6,"GetExtremePoint count");
                        for(int i=0;i<3;i++) {
                            double sign=BitConverter.Int64BitsToDouble(M.ReadInt64(Arg(dp,i,5)));
                            Need(sign==0 || sign==1 || sign==-1,"axis");
                            double value=sign<0 ? -(i+1)*0.001 : sign>0 ? (i+4)*0.001 : 0;
                            if(!OmitZ || i!=2) M.WriteInt64(Arg(dp,i+3,0x4005),BitConverter.DoubleToInt64Bits(value));
                        }
                        M.GetNativeVariantForObject(true,result);break;
                    case "AddRelation": {
                        Need(n==2 && M.ReadInt32(Arg(dp,1,3))==17,"relation arguments");
                        Array entities=ReadArray(dp,9);
                        Need((entities.Length==1 || entities.Length==2) && entities.GetValue(0)==Child.Raw &&
                            (entities.Length==1 || entities.GetValue(1)==Raw),"IDispatch entity array");
                        M.GetNativeVariantForObject(entities.Length,result);break;
                    }
                    case "InspectValues": {
                        Need(n==2,"array arguments");
                        int kind=M.ReadInt32(Arg(dp,1,3));
                        Array values=ReadArray(dp,kind);
                        if(kind==12 && values.Length!=0) {
                            Need(values.Length==4 && values.GetValue(0)==Child.Raw && values.GetValue(1)==null &&
                                (int)values.GetValue(2)==42 && (string)values.GetValue(3)=="轴","mixed VARIANT array");
                        } else if(kind==5) {
                            Need(values is double[] && ((double[])values).SequenceEqual(new[]{0.125,0.25,0.5}),"R8 array");
                        }
                        M.GetNativeVariantForObject(values.Length,result);break;
                    }
                    case "AddSpecificDimension":
                        Need(n==5 && M.ReadInt32(Arg(dp,3,3))==2,"dimension kind");
                        for(int i=0;i<3;i++)
                            Need(M.ReadInt64(Arg(dp,i,5))==BitConverter.DoubleToInt64Bits((2-i)*0.125),"dimension coordinate");
                        M.WriteInt32(Arg(dp,4,0x4003),0); Dispatch(result,Child);break;
                    case "SaveAs":
                    case "SaveAs3":
                        Need(n==(member=="SaveAs"?6:7) && TextAt(dp,0)=="法兰.SLDPRT","save path");
                        Need(M.ReadInt32(Arg(dp,1,3))==0 && M.ReadInt32(Arg(dp,2,3))==1,"save options");
                        for(int i=3;i<n-2;i++) Need(M.ReadIntPtr(Arg(dp,i,9))==IntPtr.Zero,"VT_DISPATCH null");
                        Need(M.ReadInt32(Arg(dp,n-2,0x4003))==42 && M.ReadInt32(Arg(dp,n-1,0x4003))==17,"VT_BYREF I4 input");
                        M.WriteInt32(Arg(dp,n-2,0x4003),0);M.WriteInt32(Arg(dp,n-1,0x4003),512);
                        M.GetNativeVariantForObject(true,result);break;
                    case "OpenDoc6":
                        Need(n==6 && TextAt(dp,0)=="法兰.SLDPRT" && TextAt(dp,3)=="","open arguments");
                        Need(M.ReadInt32(Arg(dp,1,3))==1 && M.ReadInt32(Arg(dp,2,3))==1,"open options");
                        M.WriteInt32(Arg(dp,4,0x4003),3);M.WriteInt32(Arg(dp,5,0x4003),9);
                        Dispatch(result,Child);break;
                    case "ActivateDoc3":
                        Need(n==4 && TextAt(dp,0)=="法兰.SLDPRT" && M.ReadInt16(Arg(dp,1,11))==0,"activate arguments");
                        Need(M.ReadInt32(Arg(dp,2,3))==1,"activate option");
                        M.WriteInt32(Arg(dp,3,0x4003),8);Dispatch(result,Child);break;
                    case "Select4":
                        Need(n==2 && M.ReadInt16(Arg(dp,0,11))==-1 && M.ReadIntPtr(Arg(dp,1,9))==Child.ptr,"unwrapped selection");
                        M.GetNativeVariantForObject(true,result);break;
                    case "FailCall":
                        RejectedCalls++;
                        M.WriteInt32(Arg(dp,0,0x4003),999);
                        if(arg!=IntPtr.Zero) M.WriteInt32(arg,0,0);
                        return unchecked((int)0x80020005);
                    case "FailWithDescription":
                        RejectedCalls++;
                        Need(ex!=IntPtr.Zero,"missing EXCEPINFO");
                        M.WriteIntPtr(ex,16,M.StringToBSTR("CAD test error"));
                        M.WriteInt32(ex,56,unchecked((int)0x80004005)); // EXCEPINFO.scode on x64
                        return unchecked((int)0x80020009);
                    case "Flip":
                        Need(n==1 && M.ReadInt16(Arg(dp,0,0x400b))==-1,"VARIANT_TRUE");
                        M.WriteInt16(Arg(dp,0,0x400b),0);M.GetNativeVariantForObject(false,result);break;
                    default: return unchecked((int)0x80020003);
                    }
                    return 0;
                } catch(Exception e) {
                    Failure=Members[id-100]+": "+e.Message;
                    return unchecked((int)0x80004005);
                }
            }
            public void Dispose() {
                M.FinalReleaseComObject(Raw);
                int left=Release(ptr);
                Need(left==0,"Outstanding native references: "+left);
                M.FreeHGlobal(ptr);
                GC.KeepAlive(callbacks);
            }
        }
        static void Need(bool ok,string detail) {if(!ok)throw new InvalidOperationException(detail);}
        static void RequireRejected(Action action,string detail) {
            try { action(); } catch(BridgeError) {return;}
            throw new InvalidOperationException(detail);
        }
        static void Exercise(Server server,Server child) {
            object raw=server.Raw;
            try {
                bool visible=(bool)((dynamic)raw).UserControl;
                throw new InvalidOperationException("Expected a type library failure: "+visible);
            } catch(COMException e) {
                Need(e.HResult==unchecked((int)0x8002802b) && server.InfoRequests>0,"wrong DLR error");
            }
            object wrapped=ComProxy.Wrap(raw);
            dynamic app=wrapped;
            Need((bool)app.UserControl && (string)app.RevisionNumber()=="34.4.1","preflight");
            Need(server.WrongKind==0 && (bool)app.UserControl() && (string)app.RevisionNumber=="34.4.1" &&
                 server.WrongKind==2,"zero-argument member fallback");
            dynamic active=app.ActiveDoc;
            Need((int)app.AddRelation(new object[]{(object)active},17)==1,"single IDispatch entity");
            Need((int)app.AddRelation(new object[]{(object)active,wrapped},17)==2,"IDispatch order");
            Need((int)app.AddRelation(new DispatchWrapper[]{new DispatchWrapper(child.Raw)},17)==1,"explicit wrapper array");
            Need((int)app.InspectValues(new object[]{(object)active,null,42,"轴"},12)==4,"mixed array");
            Need((int)app.InspectValues(new object[0],12)==0,"empty array");
            Need((int)app.InspectValues(new double[]{0.125,0.25,0.5},5)==3,"point coordinates");
            active.Name="法兰孔组";
            Need((string)active.Name=="法兰孔组","BSTR property get/put");
            object[] documents=SwBuild.Objects((object)app.GetDocuments());
            Need(documents.Length==1 && (string)((dynamic)documents[0]).Name=="法兰孔组","SAFEARRAY of documents");
            Need(SwBuild.TestIdentity(documents[0],child.Raw) && !SwBuild.TestIdentity(wrapped,child.Raw),"IUnknown identity");
            Need((bool)app.Select4(true,(object)active),"unwrapped child");
            Need((int)ComProxy.InvokeTyped((object)active,"GetType")==1,"SOLIDWORKS GetType dispatch");
            Report report=new Report();
            SwBuild.TestPart(wrapped,documents[0],report);
            foreach(int kind in new[]{2,3}) {
                child.DocumentType=kind;
                RequireRejected(()=>SwBuild.TestPart(wrapped,documents[0],report),"non-part accepted");
            }
            child.DocumentType=1;
            Need(report.DocumentTypes.SequenceEqual(new[]{1}),"rejected document type recorded as a part");
            SwBuild.TestDriving(documents[0]);
            child.ReadOnly=1;
            RequireRejected(()=>SwBuild.TestDriving(documents[0]),"read-only dimension accepted");
            SwBuild.TestHealth(documents[0],report);
            Need(report.Warnings.Count==1 && report.Warnings[0].Contains("123"),"warning flag");
            child.Warning=false;
            RequireRejected(()=>SwBuild.TestHealth(documents[0],report),"feature error accepted");
            var flag=new RefBool(true);
            Need(!(bool)ComProxy.InvokeTyped(wrapped,"Flip",flag) && !flag.Value,"VARIANT_BOOL");
            double[] b=SwBuild.TestBounds(documents[0]);
            double[] expected={-1,-2,-3,4,5,6};
            Need(expected.Length==b.Length && expected.Zip(b,(x,y)=>Math.Abs(x-y)).Max()<1e-10,"R8 outputs");
            child.OmitZ=true;
            RequireRejected(()=>SwBuild.TestBounds(documents[0]),"unwritten coordinate accepted");
            var errors=new RefInt(1);
            var warnings=new RefInt(0);
            object display=ComProxy.InvokeTyped(wrapped,"AddSpecificDimension",0.25,0.125,0.0,2,errors);
            Need(errors.Value==0 && SwBuild.TestIdentity(display,child.Raw),"AddSpecificDimension");
            var noData=new DispatchNull();
            foreach(bool modern in new[]{true,false}) {
                errors.Value=42;
                warnings.Value=17;
                bool saved=modern
                    ?(bool)ComProxy.InvokeTyped(wrapped,"SaveAs3","法兰.SLDPRT",0,1,noData,noData,errors,warnings)
                    :(bool)ComProxy.InvokeTyped(wrapped,"SaveAs","法兰.SLDPRT",0,1,noData,errors,warnings);
                Need(saved && errors.Value==0 && warnings.Value==512,"I4 outputs");
            }
            object activated=ComProxy.InvokeTyped(wrapped,"ActivateDoc3","法兰.SLDPRT",false,1,errors);
            Need(errors.Value==8 && SwBuild.TestIdentity(activated,child.Raw),"ActivateDoc3");
            object opened=ComProxy.InvokeTyped(wrapped,"OpenDoc6","法兰.SLDPRT",1,1,"",errors,warnings);
            Need(errors.Value==3 && warnings.Value==9 && SwBuild.TestIdentity(opened,child.Raw),"OpenDoc6");
            Need((string)((dynamic)opened).Name=="法兰孔组","wrapped dispatch return");
            try {
                ComProxy.InvokeTyped(wrapped,"FailCall",errors);
                throw new InvalidOperationException("DISP_E_TYPEMISMATCH ignored");
            } catch(COMException e) {Need(e.HResult==unchecked((int)0x80020005),"HRESULT");}
            Need(errors.Value==3 && server.RejectedCalls==1,"failed call copied outputs or retried");
            try {
                ComProxy.InvokeTyped(wrapped,"FailWithDescription");
                throw new InvalidOperationException("DISP_E_EXCEPTION ignored");
            } catch(COMException e) {Need(e.Message.Contains("CAD test error"),"EXCEPINFO");}
            Need(server.RejectedCalls==2,"exception retried");
            Need(server.Failure==null && child.Failure==null,"unexpected dispatch failure");
        }
        [STAThread]
        static int Main() {
            try {
                Need(IntPtr.Size==8,"Expected a 64-bit process");
                using(var child=new Server())
                using(var server=new Server()) {
                    server.Child=child;
                    try {Exercise(server,child);}
                    finally {
                        if(server.Failure!=null) Console.Error.WriteLine(server.Failure);
                        if(child.Failure!=null) Console.Error.WriteLine(child.Failure);
                    }
                }
                Console.WriteLine("PASS x64 IDispatch ABI, 0x8002802B recovery, typed outputs, SAFEARRAYs, nested identity and HRESULT (no CAD)");
                return 0;
            } catch(Exception e) {Console.Error.WriteLine(e);return 1;}
        }
    }
}
