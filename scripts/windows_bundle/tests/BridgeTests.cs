// Compile separately with /main:CadSkill.Native.BridgeTests and SwBridge.cs.
// This test entry point supplies ordinary managed objects. It never invokes Program.Main,
// the real Attach/Confirm functions, any COM lookup, or any installed CAD software.
using System;
using System.IO;
using System.Linq;
using System.Collections.Generic;
using System.Web.Script.Serialization;
using System.Globalization;
using J=System.Collections.Generic.Dictionary<string,object>;

namespace CadSkill.Native {
    internal static class BridgeTests {
        static int total=0, passed=0;
        static string simulatedReports;
        static readonly TextWriter Log=Console.Out;
        static void Assert(bool condition,string details) {
            if(!condition) throw new InvalidOperationException(details);
        }
        static void Case(string directory,string template,string sample,string mode,int expected,string phase) {
            total++;
            string prefix=Path.Combine(directory,"test_"+total);
            string target=prefix+".SLDPRT", report=prefix+".json";
            var args=new List<string>{sample,target,report};
            bool require2026=mode=="require2026" || mode=="wrong_release";
            bool prompt=mode=="confirm" || mode=="cancel" || require2026;
            if(prompt) args.Add("--confirm");
            if(require2026) args.Add("--require-sw2026");
            SimApp application=new SimApp(Plan.Read(sample),template,mode);
            bool attached=false, confirmed=false;
            if(mode=="exists") File.WriteAllText(target,"original");
            try {
                int code=Program.Run(args.ToArray(),
                    delegate { attached=true; return mode=="unavailable"?null:application; },
                    delegate(Plan p,string output) { confirmed=true; return mode!="cancel"; },
                    delegate(object app,string type,string field) {
                        if(type=="swUserPreferenceToggle_e" && field=="swInputDimValOnCreate") return 777;
                        if(type=="swUserPreferenceStringValue_e" && field=="swDefaultTemplatePart") return 778;
                        throw new Exception("Unexpected preference key");
                    },true);
                J r=new JavaScriptSerializer().DeserializeObject(File.ReadAllText(report)) as J;
                string state=(string)r["status"];
                string detail=Path.GetFileName(sample)+" "+mode+" status="+state+" code="+code+" phase="+r["phase"]+" "+r["message"];
                Assert(state!="verified" && code!=0 && (bool)r["simulation"],"Simulation confused with real run");
                Assert(!application.UserTouched && !application.Existing.Closed,"Pre-existing document changed");
                Assert(confirmed==prompt,"Confirmation missing");
                Assert(attached==(mode!="cancel" && mode!="exists"),"Attachment ordering invalid");
                Assert(code==expected && (string)r["phase"]==phase,detail);
                if(mode=="hidden_initial" || mode=="wrong_count") Assert(!application.Created,"Started with an unsafe session");
                if(mode.StartsWith("hidden_",StringComparison.Ordinal)) {
                    Assert((string)r["stop_reason"]=="hidden_document","No hidden document warning");
                    Assert(application.Closes==(mode=="hidden_probe"?1:0),"CloseDoc could have closed a hidden document");
                }
                if(mode=="switch_save") Assert(!application.TempSaved,"Saved after a document switch");
                if(mode=="switch_dimension") Assert(application.Adds==0,"Dimensioned after a document switch");
                if(mode=="wrong_release") Assert(!application.Created && application.Toggles==0,"Wrong version modified");
                if(mode=="exists") Assert(File.ReadAllText(target)=="original","Overwrote protected target");
                if(mode=="disabled") Assert(application.Toggles==0 && !application.Preference,"Toggle state changed");
                else if(mode!="no_restore") Assert(application.Preference,"Original preference not restored");
                if(mode=="busy_restore") Assert(application.BusyRetries>0,"Transient RPC failure was not exercised");
                if(phase=="edit_probe") {
                    Assert((bool)((J)r["edit_probe"])["restored"],"Unrestored staging part after a failed edit check");
                    Assert(!File.Exists(target),"A failed edit probe published a part");
                }
                if(phase=="diameter_probe") {
                    Assert((bool)((J)r["diameter_probe"])["restored"],"Unrestored hole after a failed diameter trial");
                    Assert(!File.Exists(target),"A failed diameter trial published a part");
                }
                if(expected==10) {
                    using(var sha=System.Security.Cryptography.SHA256.Create())
                        Assert((string)r["plan_sha256"]==BitConverter.ToString(sha.ComputeHash(File.ReadAllBytes(sample)))
                            .Replace("-","").ToLowerInvariant(),"Wrong input plan fingerprint");
                    Assert(application.Opens==2 && application.Closes==2 && application.ActiveDoc==application.Part,detail);
                    Assert(state=="simulated" && application.Adds>0 && File.Exists(target),detail);
                    Assert((bool)r["dimensions_verified"] && (bool)r["edit_probe_verified"] &&
                        (bool)r["sketches_verified"] && (bool)r["volume_verified"] && (bool)r["bounds_verified"],detail);
                    Assert(((object[])r["readback"]).Length==application.Plan.Steps.Count,detail);
                    Assert((int)r["verified_fixed_circle_centers"]==application.Plan.Steps.Where(s=>s.Profile=="circle").Sum(s=>s.Centers.Length),detail);
                    var pairs=application.Plan.Steps.Where(s=>s.Pilot!=null).ToArray();
                    Assert(r.ContainsKey("document_types") && ((object[])r["document_types"]).Cast<int>().SequenceEqual(new[]{1,1,1}),
                           "Part type was not checked at creation and both reopens");
                    if(pairs.Length>0) {
                        J trial=(J)r["diameter_probe"];
                        Assert((string)trial["pilot_id"]==pairs[0].Pilot.Id && (bool)trial["restored"] && !(bool)trial["saved_changes"] &&
                               Convert.ToDouble(trial["probe_mm"])<pairs[0].Pilot.Diameter &&
                               Math.Abs(Convert.ToDouble(trial["restored_mm"])-pairs[0].Pilot.Diameter)<1e-7 &&
                               Convert.ToDouble(trial["probe_volume_mm3"])>Convert.ToDouble(trial["original_volume_mm3"]) &&
                               (int)trial["paired_centers_checked"]==pairs.Sum(s=>s.Centers.Length),
                               "Missing reversible through-hole diameter edit");
                    } else Assert(!r.ContainsKey("diameter_probe"),"This model has no paired hole");
                    var links=(object[])r["counterbore_links"];
                    Assert(links.Length==pairs.Length,"Incorrect number of verified counterbore pairs");
                    Assert((int)((J)r["edit_probe"])["paired_centers_checked"]==pairs.Sum(s=>s.Centers.Length),
                        "Edit probe skipped paired centers");
                    for(int i=0;i<links.Length;i++) {
                        J row=(J)links[i];
                        Assert((string)row["pilot_id"]==pairs[i].Pilot.Id &&
                               (string)row["counterbore_id"]==pairs[i].Id &&
                               (int)row["centers"]==pairs[i].Centers.Length,"Incorrect paired hole receipt");
                    }
                    if(simulatedReports!=null && mode=="standard") {
                        string file=Path.GetFileName(sample)+".simulated.json";
                        File.Copy(report,Path.Combine(simulatedReports,file),false);
                    }
                }
                if(mode=="no_restore") Assert(((object[])r["warnings"]).Length>0,detail);
                if(mode=="save_warning") Assert((int)r["save_warnings"]==4,detail);
                passed++;
                Log.WriteLine("PASS "+Path.GetFileName(sample)+" / "+mode);
            } catch(Exception e) { Log.WriteLine("FAIL "+mode+" "+e.Message); }
            finally {
                // Delete only the individual mock files created in this new private test directory.
                foreach(string file in application.Files.Concat(new[]{target,report})) {
                    if(Path.GetDirectoryName(file)==directory && File.Exists(file)) File.Delete(file);
                }
            }
        }
        static void RejectBadPair(string folder,string sample,string mode) {
            total++;
            var codec=new JavaScriptSerializer();
            J plan=(J)codec.DeserializeObject(File.ReadAllText(sample));
            object[] steps=(object[])plan["features"];
            J seat=(J)steps.Last(),pilot=(J)steps[steps.Length-2];
            if(mode=="pilot") seat["counterbore_of"]="f1";
            if(mode=="misaligned") ((object[])((object[])seat["centers"])[0])[0]=0;
            if(mode=="count") seat["centers"]=new object[]{((object[])seat["centers"])[0]};
            if(mode=="diameter") seat["diameter"]=pilot["diameter"];
            if(mode=="depth") seat["depth"]=seat["z"];
            string input=Path.Combine(folder,"invalid-"+mode+".json");
            File.WriteAllText(input,codec.Serialize(plan));
            try {
                Plan.Read(input);
                throw new Exception("Invalid counterbore plan accepted: "+mode);
            } catch(BridgeError error) {
                Assert(error.Message.Contains("沉孔"),"Expected a paired-hole diagnostic: "+mode);
                passed++;
                Log.WriteLine("PASS rejected counterbore / "+mode);
            } finally { File.Delete(input); }
        }
        public static int Main(string[] argv){
            string folder=Path.GetFullPath("test-"+Guid.NewGuid().ToString("N"));
            Directory.CreateDirectory(folder);
            string template=Path.Combine(folder,"empty-test.prtdot");
            File.WriteAllText(template,"SIMULATION ONLY");
            Console.SetOut(TextWriter.Null);
            try {
                string samples=Path.GetFullPath(argv.Length>0?argv[0]:"../samples");
                if(argv.Length==2) simulatedReports=Path.GetFullPath(argv[1]);
                string flange=Path.Combine(samples,"flange.plan.json");
                string standard=Path.Combine(folder,"swconst.tlb");
                foreach(string p in new[]{folder,folder+"\\",Path.Combine(folder,"SLDWORKS.exe"),"\""+Path.Combine(folder,"sldworks.exe")+"\""}) {
                    total++;
                    Assert(SwConstants.LibraryPath(p)==standard,"Unexpected swconst path");
                    passed++;
                }
                foreach(string sample in Directory.GetFiles(samples,"*.plan.json"))
                    Case(folder,template,sample,"standard",10,"complete");
                foreach(string bad in new[]{"pilot","misaligned","count","diameter","depth"})
                    RejectBadPair(folder,flange,bad);
                foreach(string ok in new[]{"disabled","offset","legacy","inactive","save_warning","confirm","point_fallback","relation_fallback"}) Case(folder,template,flange,ok,10,"complete");
                Case(folder,template,Path.Combine(samples,"fixture.plan.json"),"swapped",10,"complete");
                Case(folder,template,flange,"modern",10,"complete");
                Case(folder,template,flange,"numeric_bool",10,"complete");
                Case(folder,template,flange,"empty_session",10,"complete");
                Case(folder,template,flange,"busy_restore",10,"complete");
                Case(folder,template,flange,"require2026",10,"complete");
                Case(folder,template,flange,"wrong_release",2,"preflight");
                Case(folder,template,flange,"cancel",3,"confirm");
                Case(folder,template,flange,"unavailable",2,"attach");
                Case(folder,template,flange,"old",2,"preflight");
                Case(folder,template,flange,"invisible",2,"preflight");
                Case(folder,template,flange,"unowned",2,"preflight");
                foreach(string bad in new[]{"exists:validation","no_template:new_document","existing:new_document",
                    "readonly_dim:sketch","driven:sketch","no_restore:sketch","dim_error:sketch","interrupted:sketch",
                    "switched:sketch","failed_rebuild:feature","bad_feature:feature","multibody:step_verification",
                    "switch_dimension:sketch","switch_save:save","hidden_initial:new_document","wrong_count:new_document",
                    "hidden_close:close_staging","hidden_probe:close_probe",
                    "overconstrained:step_verification","bad_volume:step_verification","save_error:save","bad_header:close_staging",
                    "cannot_open:probe_reopen","wrong_doc:probe_reopen","readonly:probe_reopen","no_effect:edit_probe",
                    "missing_feature:readback","missing_child:readback","missing_dim:readback","wrong_type:readback",
                    "wrong_dim:readback","bad_readback_volume:geometry","bad_bounds:geometry",
                    "lost_center:readback","moved_center:readback","cannot_fix:sketch",
                    "reordered:readback","probe_center:edit_probe","probe_face:edit_probe","probe_offset:edit_probe",
                    "new_assembly:new_document","open_assembly:probe_reopen","final_drawing:final_reopen",
                    "invalid_boolean:preflight","null_boolean:preflight","bad_selection:sketch",
                    "modern_invalid:close_staging","modern_huge:close_staging","modern_truncated:close_staging","ole_stub:close_staging",
                    "rebuild_warning:save","repair_warning:probe_reopen","already_open:final_reopen",
                    "hole_no_effect:diameter_probe","hole_wrong_sign:diameter_probe","hole_shift:diameter_probe"}) {
                    string[] values=bad.Split(':'); Case(folder,template,flange,values[0],1,values[1]);
                }
            } finally {
                File.Delete(template);
                Directory.Delete(folder,false);
            }
            Log.WriteLine("OFFLINE SIMULATION ONLY "+passed+" / "+total);
            return passed==total?0:1;
        }
    }
    internal class SimApp {
        public string Template,Mode;
        public Plan Plan;
        public SimDoc Existing,Part;
        public SimDoc ActiveDoc {get;set;}
        public bool Preference=true;
        public bool Created,TempSaved,UserTouched;
        public int Toggles,Opens,Closes,Adds;
        public int BusyRetries;
        readonly System.Diagnostics.Stopwatch busy=new System.Diagnostics.Stopwatch();
        public readonly List<string> Files=new List<string>();
        public SimApp(Plan plan,string template,string mode) {
            Plan=plan; Mode=mode; Template=template; Existing=new SimDoc(this); ActiveDoc=Existing;
            Existing.PathName=Path.Combine(Path.GetDirectoryName(template),"User_existing.SLDPRT");
            if(mode=="disabled") Preference=false;
            if(mode=="empty_session") ActiveDoc=null;
        }
        public string RevisionNumber(){return Mode=="legacy"?"25.1.0":Mode=="old"?"24.1.0":Mode=="require2026"?"34.4.1":"33.0.0";}
        public bool Visible{get{return Mode!="invisible";}}
        public object UserControl{get{
            if(Mode=="numeric_bool")return (short)-1;
            if(Mode=="invalid_boolean")return 2;
            if(Mode=="null_boolean")return null;
            return Mode!="unowned";
        }}
        public string GetUserPreferenceStringValue(int key){
            if(key!=778) throw new Exception("Wrong template preference");
            return Mode=="no_template"?"":Template;
        }
        public object[] GetDocuments(){
            bool hasPart=Part!=null && !Part.Closed;
            if(Mode=="empty_session") return hasPart?new object[]{Part}:null;
            return hasPart?new object[]{Existing,Part}:new object[]{Existing};
        }
        public int GetDocumentCount(){return (GetDocuments()??new object[0]).Length+(Mode=="wrong_count"?1:0);}
        public SimDoc NewDocument(string template,int paper,double w,double h) {
            if(Mode=="existing") return Existing;
            Part=new SimDoc(this); ActiveDoc=Part; Created=true; return Part;
        }
        public bool GetUserPreferenceToggle(int key){if(key!=777) throw new Exception("Wrong preference key");return Preference;}
        public bool SetUserPreferenceToggle(int key,bool value){
            if(key!=777) throw new Exception("Wrong preference key");
            Toggles++;
            if(Mode=="no_restore" && value) return false;
            if(Mode=="busy_restore" && value) {
                if(!busy.IsRunning) busy.Start();
                if(busy.ElapsedMilliseconds<80) {
                    BusyRetries++;
                    throw new System.Runtime.InteropServices.COMException("Busy",unchecked((int)0x8001010A));
                }
            }
            Preference=value; return true;
        }
        public SimApp GetMathUtility(){ return this; }
        public SimPoint CreatePoint(double[] d){return new SimPoint{ArrayData=(double[])d.Clone()};}
        public void CloseDoc(string name) {
            if(ActiveDoc!=Part || name!=Part.GetTitle()){UserTouched=true;throw new Exception("Wrong document closed");}
            if(!Existing.Visible) Existing.Closed=true;
            Closes++; Part.Closed=true; ActiveDoc=Mode=="empty_session"?null:Existing;
        }
        public SimDoc OpenDoc6(string path,int docType,int flags,string config,out int error,out int warning) {
            error=0; warning=0; Opens++;
            if(Mode=="repair_warning" && Opens==1) warning=0x40000;
            if(Mode=="already_open" && Opens==2) warning=0x80;
            if(!File.Exists(path)) throw new Exception("Missing saved test document");
            if(Mode=="cannot_open") { error=1;return null; }
            if(Mode=="wrong_doc") return Existing;
            Part.PathName=path; Part.Closed=false; ActiveDoc=Part;
            if(Mode=="missing_child" && Opens==2) Part.Features.Last().Child=null;
            if(Mode=="missing_feature" && Opens==2) Part.Features.RemoveAt(Part.Features.Count-1);
            if(Mode=="wrong_type" && Opens==2) Part.Features.Last().Type="Imported";
            if(Mode=="missing_dim" && Opens==2) Part.Features[1].Dims.Clear();
            if(Mode=="wrong_dim" && Opens==2) Part.Features[1].Dims["D1"].Value*=1.3;
            if(Mode=="reordered" && Opens==2) Part.Features.Reverse(2,2);
            if(Mode=="inactive") ActiveDoc=Existing;
            return Part;
        }
        public SimDoc ActivateDoc3(string name,bool flag,int mode,out int error){error=0;return ActiveDoc=Part;}
    }

    internal class SimPoint {
        public double[] ArrayData {get;set;}
        public SimPoint MultiplyTransform(object tr) {
            SimFeature f=(SimFeature)tr;
            SimDoc d=f.Doc;
            ArrayData[2]-=f.SketchZ;
            if(d.App.Mode=="swapped") {double old=ArrayData[0];ArrayData[0]=-ArrayData[1];ArrayData[1]=old;}
            return this;
        }
    }
    internal class SimEntity {
        internal SimDoc Doc;
        internal double Length,Z;
        public double X{get;set;}
        public double Y{get;set;}
        public SimEntity Center;
        public bool Fixed,Point;
        public SimEntity GetCenterPoint2(){
            if(Doc.App.Mode=="point_fallback") return null;
            if(Doc.App.Mode=="moved_center" && Doc.App.Opens==2) Center.X+=0.0003;
            if((Doc.App.Mode=="probe_center" && Doc.App.Opens==1 && Math.Abs(Doc.Delta)>1e-10) ||
               (Doc.App.Mode=="hole_shift" && Doc.HoleDelta()>1e-10))
                return new SimEntity{Doc=Doc,Point=true,Fixed=true,X=Center.X+0.0003,Y=Center.Y};
            return Center;
        }
        public object[] GetRelations(){
            if(!Fixed || (Doc.App.Mode=="lost_center" && Doc.App.Opens==2)) return null;
            return new object[]{this};
        }
        public int GetRelationType(){return 17;}
        public bool Select4(bool append,object data) {
            if(data!=Doc) throw new InvalidOperationException("Select4 requires selection data");
            if(!append) Doc.Selected.Clear();
            Doc.Selected.Add(this); return true;
        }
        public object GetStartPoint2(){return new SimEntity{Doc=Doc};}
        public object GetEndPoint2(){return new SimEntity{Doc=Doc};}
    }
    internal class SimDim {
        public string Name {get;set;}
        public bool ReadOnly {get;set;}
        public int DrivenState {get;set;}
        public double Value;
        public SimDim GetDimension2(int index){return this;}
        public object GetSystemValue3(int conf,object names){return new double[]{Value};}
        public int SetSystemValue3(double val,int conf,object names) {if(ReadOnly) return 3;Value=val;return 0;}
    }
    internal class SimFeature {
        public string Name {get;set;}
        public string Type;
        public SimFeature Child;
        public SimDoc Doc;
        public double Depth,Offset,SketchZ;
        public int Ending;
        public readonly Dictionary<string,SimDim> Dims=new Dictionary<string,SimDim>();
        public readonly List<SimEntity> Segs=new List<SimEntity>();
        public SimDim AddDim(double v){
            string n="D"+(Dims.Count+1);
            SimDim d=new SimDim{Name=n,Value=v,DrivenState=Doc.App.Mode=="driven"?1:2,ReadOnly=Doc.App.Mode=="readonly_dim"};
            Dims.Add(n,d); return d;
        }
        public SimFeature Transform{get{return this;}}
        public double[] ArrayData{get{return new double[]{1,0,0,0,1,0,0,0,1,0,0,0,1,0,0,0};}}
        public object ModelToSketchTransform {get{return this;}}
        public SimFeature RelationManager{get{return this;}}
        public object AddRelation(object[] points,int type){
            SimEntity p=(SimEntity)points[0];
            if(type!=17 || !p.Point || p.Center!=null) throw new Exception("Only center points may be fixed");
            if(Doc.App.Mode=="relation_fallback" || Doc.App.Mode=="cannot_fix") return null;
            p.Fixed=true; return p;
        }
        public object[] GetSketchPoints2(){return Segs.Select(o=>(object)o.Center).ToArray();}
        public SimFeature GetSpecificFeature2(){return this;}
        public SimFeature GetFirstSubFeature(){return Child;}
        public SimFeature GetNextSubFeature(){return null;}
        public SimFeature GetNextFeature(){
            int next=Doc.Features.IndexOf(this)+1;
            return next<Doc.Features.Count?Doc.Features[next]:null;
        }
        public string GetTypeName2() {return Type;}
        public string GetTypeName() {return Type;}
        public bool Select2(bool append,int mark){
            if(Type=="RefPlane") Doc.SketchZ=0; else Doc.Picked=this;
            return true;
        }
        public object[] GetSketchSegments(){return Segs.ToArray();}
        public int GetConstrainedStatus(){return Doc.App.Mode=="overconstrained"?4:2;}
        public bool IsSuppressed(){return false;}
        public int GetErrorCode2(out bool warning){warning=false;return Doc.App.Mode=="bad_feature"?7:0;}
        public SimFeature GetDefinition(){return this;}
        public int GetEndCondition(bool forward){return Ending;}
        public double GetDepth(bool forward){return Dims.ContainsKey("D1")?Dims["D1"].Value:Depth;}
        public int FromType {get{return Offset>0?3:0;}}
        public double FromOffsetDistance {get{return Offset;}}
    }
    internal class SimFace {
        public SimDoc Doc;
        public double Height;
        public SimFace GetSurface(){return this;}
        public bool IsPlane(){return true;}
        public double[] Normal{get{return new double[]{0,0,1};}}
        public double[] PlaneParams{get{return new double[]{0,0,1,0,0,Height};}}
        public bool Select4(bool append,object data){Doc.SketchZ=Height;return data==Doc;}
    }
    internal class SimDoc {
        public SimApp App;
        public string PathName="";
        public bool Closed;
        public double SketchZ;
        public List<SimFeature> Features=new List<SimFeature>();
        public List<SimEntity> Selected=new List<SimEntity>();
        public SimFeature Picked;
        public int N;
        public SimDoc(SimApp app) {
            App=app;
            Features.Add(new SimFeature{Name="基准面",Type="RefPlane",Doc=this});
        }
        public string GetPathName(){return PathName;}
        public bool Visible{get{
            return this!=App.Existing || !(App.Mode=="hidden_initial" || (App.Mode=="hidden_close" && App.TempSaved) ||
                (App.Mode=="hidden_probe" && App.Opens==1));
        }}
        public new int GetType(){
            if(App.Mode=="new_assembly" && App.Opens==0 || App.Mode=="open_assembly" && App.Opens==1) return 2;
            if(App.Mode=="final_drawing" && App.Opens==2) return 3;
            return 1;
        }
        public SimDoc SelectionManager {get{return this;}}
        public object CreateSelectData(){return App.Mode=="bad_selection"?null:this;}
        public string GetTitle(){return Path.GetFileName(PathName);}
        public bool GetSaveFlag(){return false;}
        public bool IsOpenedReadOnly(){return App.Mode=="readonly";}
        public double Delta;
        public bool EditRebuild3(){
            if(App.Opens==1) {
                var first=App.Plan.Steps[0];
                Delta=Features[1].Dims["D1"].Value-first.Depth/1000;
                for(int i=0;i<N;i++) {
                    Step step=App.Plan.Steps[i];
                    if(!step.DependsOn(first)) continue;
                    SimFeature feature=Features[i+1];
                    double height=step.Z/1000+Delta;
                    if(feature.Offset>0) {
                        if(App.Mode!="probe_offset") feature.Offset=height;
                    } else if(App.Mode!="probe_face") feature.Child.SketchZ=height;
                }
            }
            return App.Mode!="failed_rebuild";
        }
        public object[] GetBodies2(int type,bool visible){
            if(type!=0 || N==0) return null;
            return App.Mode=="multibody"?new object[]{this,this}:new object[]{this};
        }
        public object[] GetFaces(){
            if(App.Mode=="offset" || App.Mode=="probe_offset")return new object[0];
            return App.Plan.Steps.Take(N).Where(s=>s.Boss).Select(s=>new SimFace{Doc=this,Height=(s.Z+s.Depth)/1000}).Cast<object>().ToArray();
        }
        public double HoleDelta(){
            if(App.Opens!=1) return 0;
            Step seat=App.Plan.Steps.FirstOrDefault(s=>s.Pilot!=null);
            if(seat==null) return 0;
            return seat.Pilot.Diameter-Features[App.Plan.Steps.IndexOf(seat.Pilot)+1].Child.Dims["D1"].Value*1000;
        }
        public double[] GetMassProperties(double density){
            // Fixture volumes are an oracle for protocol tests, not computed part geometry.
            double v=App.Plan.Steps[N-1].Volume;
            if(App.Mode!="no_effect") v*=Features[1].Dims["D1"].Value*1000/App.Plan.Steps[0].Depth;
            if(App.Mode!="hole_no_effect") v+=(App.Mode=="hole_wrong_sign"?-100:100)*HoleDelta();
            if(App.Mode=="bad_volume" || (App.Mode=="bad_readback_volume" && App.Opens==2)) v*=1.03;
            return new double[]{0,0,0,v/1e9};
        }
        public bool GetExtremePoint(double a,double b,double c,out double x,out double y,out double z){
            double[] v=App.Plan.Bounds;
            x=v[a>0?3:0]/1000; y=v[b>0?4:1]/1000; z=v[c>0?5:2]/1000;
            if(App.Mode=="bad_bounds") x+=0.1;
            return true;
        }
        public SimFeature FirstFeature(){return Features[0];}
        public SimDoc SketchManager{get{return this;}}
        public SimDoc FeatureManager{get{return this;}}
        public SimDoc Extension{get{
            if(App.Mode=="switch_dimension" || (App.Mode=="switch_save" && N==App.Plan.Steps.Count))
                App.ActiveDoc=App.Existing;
            return this;
        }}
        public SimFeature ActiveSketch {get;set;}
        public bool AddToDB{get;set;}
        public void ClearSelection2(bool all){Selected.Clear();}
        public void SketchAddConstraints(string type){
            if(Selected.Count==0) throw new Exception("Missing selection");
            if(type=="sgFIXED") {
                if(!Selected[0].Point) throw new Exception("Cannot fix entire circle");
                if(App.Mode!="cannot_fix") Selected[0].Fixed=true;
            }
        }
        public void InsertSketch(bool rebuild){
            if(ActiveSketch==null) {
                ActiveSketch=new SimFeature{Type="ProfileFeature",Name="SK"+N,Doc=this,SketchZ=SketchZ};
                Features.Add(ActiveSketch);
            } else ActiveSketch=null;
        }
        SimEntity Entity(double len,double x,double y){
            if(!AddToDB || ActiveSketch==null) throw new Exception("No active sketch");
            SimEntity item=new SimEntity{Doc=this,Length=len,X=x,Y=y,Z=0};
            ActiveSketch.Segs.Add(item); return item;
        }
        public object CreateLine(double x,double y,double z,double u,double v,double w){
            return Entity(Math.Sqrt((u-x)*(u-x)+(v-y)*(v-y)),(x+u)/2,(y+v)/2);
        }
        public object CreateCircleByRadius(double x,double y,double z,double r){
            if(r<=0) throw new Exception("Invalid circle");
            var arc=Entity(2*r,x,y);
            arc.Center=new SimEntity{Doc=this,Point=true,X=x,Y=y};return arc;
        }
        public object CreateArc(double x,double y,double z,double a,double b,double c,double u,double v,double w,short dir){
            if(dir!=1 && dir!=-1) throw new Exception("Invalid arc direction");
            if(Math.Abs((a-x)*(a-x)+(b-y)*(b-y)-(u-x)*(u-x)-(v-y)*(v-y))>1e-9) throw new Exception("Invalid arc radius");
            return Entity(2*Math.Sqrt((u-x)*(u-x)+(v-y)*(v-y)),x,y);
        }
        public SimDim AddSpecificDimension(double x,double y,double z,int mode,out int error){
            if(App.Preference || AddToDB || Selected.Count==0) throw new Exception("Unsafe dimension call");
            App.Adds++; error=0;
            if(App.Mode=="dim_error") { error=1; return null; }
            if(App.Mode=="interrupted") throw new InvalidOperationException("Simulated exception");
            if(App.Mode=="switched") App.ActiveDoc=App.Existing;
            double v=Selected[0].Length;
            if(Selected.Count==2) v=Math.Abs(mode==11?Selected[0].X-Selected[1].X:Selected[0].Y-Selected[1].Y);
            return ActiveSketch.AddDim(v);
        }
        SimFeature Feature(bool boss,object[] args){
            if(args.Length!=(boss?23:27)) throw new Exception("COM signature mismatch");
            Step step=App.Plan.Steps[N];
            if(boss!=step.Boss || (bool)args[2]!=step.Through || (int)args[3]!=(step.Through?1:0) || (bool)args[1])
                throw new Exception("Feature operation or orientation mismatch");
            int idx=boss?20:23;
            double offset=(double)args[idx+1];
            if(Math.Abs((SketchZ+offset)*1000-step.Z)>1e-5 || (offset!=0 && (int)args[idx]!=3))
                throw new Exception("Incorrect sketch offset");
            var f=new SimFeature{Type=boss?"Boss":"Cut",Name="F"+N,Doc=this,Depth=(double)args[5],Ending=(int)args[3],Offset=offset,Child=Picked};
            if(f.Depth>0) f.AddDim(f.Depth);
            if(offset>0) f.AddDim(offset);
            Features.Remove(Picked); Features.Add(f);
            N++; return f;
        }
        public object FeatureExtrusion3(params object[] args){return Feature(true,args);}
        public object FeatureCut4(params object[] args){return Feature(false,args);}
        public SimDim Parameter(string key){
            string[] p=key.Split('@');
            foreach(SimFeature feat in Features)
                foreach(SimFeature f in new SimFeature[]{feat,feat.Child})
                    if(f!=null && f.Name==p[1] && f.Dims.ContainsKey(p[0])) return f.Dims[p[0]];
            return null;
        }
        public SimDoc GetEquationMgr(){return this;}
        public int Add2(int index,string text,bool solve){return text.Contains("=") && solve?0:-1;}
        public bool SaveAs(string path,int ver,int opt,object data,out int errors,out int warnings) {
            if(App.Mode!="legacy") throw new Exception("Unexpected legacy save");
            return SaveAs3(path,ver,opt,data,null,out errors,out warnings);
        }
        public bool SaveAs3(string path,int ver,int opt,object data,object adv,out int errors,out int warnings) {
            if(this==App.Existing) {App.UserTouched=true;throw new Exception("Existing doc touched");}
            errors=0; warnings=0;
            if(App.Mode=="save_error"){errors=32;return false;}
            if(App.Mode=="save_warning") warnings=4;
            if(App.Mode=="rebuild_warning") warnings=2|4;
            PathName=path;
            using(var f=new FileStream(path,FileMode.CreateNew)){
                byte[] header={0xd0,0xcf,0x11,0xe0,0xa1,0xb1,0x1a,0xe1};
                if(App.Mode.StartsWith("modern",StringComparison.Ordinal)) {
                    byte[] block=new byte[84]; block[7]=4;
                    block[13]=20;block[15]=6;block[17]=8;
                    block[27]=25;block[31]=100;block[35]=7;
                    if(App.Mode=="modern_invalid") block[35]=0;
                    if(App.Mode=="modern_huge") block[30]=255;
                    f.Write(block,0,block.Length);
                } else if(App.Mode!="bad_header") {
                    f.Write(header,0,8);
                    if(App.Mode!="ole_stub") {
                        f.Position=26;
                        f.Write(new byte[]{3,0,254,255,9,0,6,0},0,8);
                        f.Position=44; f.WriteByte(1);
                    }
                }
                byte[] label=System.Text.Encoding.ASCII.GetBytes("SIMULATION ONLY. NOT A CAD FILE.");
                f.Write(label,0,label.Length);
                f.SetLength(App.Mode=="modern_truncated"?511:1536);
            }
            App.Files.Add(path);
            App.TempSaved=true;
            return true;
        }
    }
}
