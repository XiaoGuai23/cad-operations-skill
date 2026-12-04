"""End-to-end Unified Network Model Builder, Multi-Sheet CAD Drafter, Closed-Loop Auditor, and Deliverable Exporter.

Strictly consumes:
- intermediate/building_model/building_model.json
- intermediate/extracted_data/calculation_book_structured.json
- intermediate/building_model/2某综合楼_converted.dxf

And generates from ONE unified `HeatingNetworkModel`:
- intermediate/network_model/heating_network_model.json
- output/dxf/暖施-01..05.dxf
- output/dwg/暖施-01..05.dwg (verified AC1032 DWG round-trip via LibreDWG)
- output/pdf/暖施-01..05.pdf + 某综合楼供暖工程施工图册_全套合并.pdf
- output/previews/* (CAD color PNGs, monochrome B&W print PNGs, and zoomed inspection crops)
- validation/hvac_audit_report.json
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from cad_skill_core.cad_drivers.native_ops import convert_dxf_to_dwg_verified
from cad_skill_core.hvac import (
    HeatingNetworkModel,
    PipeSegmentEdge,
    RadiatorGroupNode,
    RiserGroupNode,
    ScheduleEntry,
    SpecialtyDeviceNode,
    audit_hvac_drawing_set,
    export_hvac_sheet_pdf_png,
    generate_hvac_axonometric_sheet,
    generate_hvac_floor_plan_sheet,
    generate_hvac_notes_and_schedule_sheet,
    merge_pdf_sheets,
    validate_heating_network_model,
)

CASE_DIR = Path(__file__).resolve().parents[1]


def build_unified_network_model() -> HeatingNetworkModel:
    b_model = json.loads((CASE_DIR / "intermediate/building_model/building_model.json").read_text(encoding="utf-8"))
    c_book = json.loads((CASE_DIR / "intermediate/extracted_data/calculation_book_structured.json").read_text(encoding="utf-8"))
    disc_rep = json.loads((CASE_DIR / "validation/data_consistency_report.json").read_text(encoding="utf-8"))

    # Exact collision-free riser & radiator coordinates relative to building_origin_mm (59000 x 16800 mm)
    # Verified against all walls, partitions, doors, windows, stairwells (13700..17600 & 41400..45300), and restroom stalls
    riser_placement_map: dict[str, dict[str, Any]] = {
        "L1":  {"side": "north", "bay": 1, "rx": 6550.0,  "ry": 16220.0, "rad_x": 8150.0,  "rad_y": 16220.0},
        "L2":  {"side": "north", "bay": 2, "rx": 14350.0, "ry": 16220.0, "rad_x": 15950.0, "rad_y": 16220.0},
        "L3":  {"side": "north", "bay": 3, "rx": 22150.0, "ry": 16220.0, "rad_x": 23850.0, "rad_y": 16220.0},
        "L4":  {"side": "north", "bay": 4, "rx": 36850.0, "ry": 16220.0, "rad_x": 35150.0, "rad_y": 16220.0},
        "L5":  {"side": "north", "bay": 5, "rx": 38150.0, "ry": 16220.0, "rad_x": 39750.0, "rad_y": 16220.0},
        "L6":  {"side": "north", "bay": 6, "rx": 45950.0, "ry": 16220.0, "rad_x": 47550.0, "rad_y": 16220.0},
        "L7":  {"side": "south", "bay": 1, "rx": 6550.0,  "ry": 580.0,   "rad_x": 8150.0,  "rad_y": 580.0},
        "L8":  {"side": "south", "bay": 2, "rx": 20850.0, "ry": 580.0,   "rad_x": 19300.0, "rad_y": 580.0},
        "L9":  {"side": "south", "bay": 3, "rx": 22150.0, "ry": 580.0,   "rad_x": 23750.0, "rad_y": 580.0},
        "L10": {"side": "south", "bay": 4, "rx": 36850.0, "ry": 580.0,   "rad_x": 35250.0, "rad_y": 580.0},
        "L11": {"side": "south", "bay": 5, "rx": 38150.0, "ry": 580.0,   "rad_x": 39700.0, "rad_y": 580.0},
        "L12": {"side": "south", "bay": 6, "rx": 45950.0, "ry": 580.0,   "rad_x": 47550.0, "rad_y": 580.0},
        "L13": {"side": "west_end", "bay": 0, "rx": 620.0,   "ry": 560.0, "rad_x": 1750.0,  "rad_y": 560.0},
        "L14": {"side": "west_end", "bay": 0, "rx": 5280.0,  "ry": 560.0, "rad_x": 4150.0,  "rad_y": 560.0},
        "L15": {"side": "east_end", "bay": 7, "rx": 53720.0, "ry": 560.0, "rad_x": 54850.0, "rad_y": 560.0},
        "L16": {"side": "east_end", "bay": 7, "rx": 58380.0, "ry": 560.0, "rad_x": 57250.0, "rad_y": 560.0},
    }

    rooms_by_id = {rm["room_id"]: rm for rm in c_book["rooms"]}
    riser_room_suffix = {
        "L1": "07", "L2": "08", "L3": "09", "L4": "10", "L5": "11", "L6": "12",
        "L7": "01", "L8": "02", "L9": "03", "L10": "04", "L11": "05", "L12": "06",
        "L13": "14", "L14": "15", "L15": "16", "L16": "17",
    }

    risers: list[RiserGroupNode] = []
    radiators: list[RadiatorGroupNode] = []
    pipe_segments: list[PipeSegmentEdge] = []
    devices: list[SpecialtyDeviceNode] = []

    for r_data in c_book["risers"]:
        rid = r_data["riser_id"]
        pm = riser_placement_map[rid]
        riser_node = RiserGroupNode(
            riser_id=rid,
            position_label=r_data["position_desc"],
            room_range=r_data["room_range"],
            side=pm["side"],
            bay_index=pm["bay"],
            x_mm=pm["rx"],
            y_mm=pm["ry"],
            supply_offset_dx_mm=-160.0,
            return_offset_dx_mm=160.0,
            floors_served=(1, 2, 3, 4, 5),
            heat_load_w=r_data["heat_load_w"],
            flow_kg_h=r_data["flow_kg_h"],
            total_room_sections=r_data["total_room_sections"],
            sections_by_floor=r_data["sections_by_floor"],
            diameters_by_segment=r_data["riser_diameters_by_segment"],
            loop_dp_kpa=r_data["loop_dp_kpa"],
            balancing_dp_pa=r_data["balancing_valve_dp_pa"],
        )
        risers.append(riser_node)

        # Vertical riser supply & return segments + top vent + bottom balancing valve
        dn_hi = r_data["riser_diameters_by_segment"]["5F_to_4F"]
        pipe_segments.append(
            PipeSegmentEdge(
                segment_id=f"{rid}-SUPP",
                role="riser_supply",
                dn=dn_hi,
                start_xyz_mm=(pm["rx"] - 160.0, pm["ry"], 16000.0),
                end_xyz_mm=(pm["rx"] - 160.0, pm["ry"], 250.0),
                nominal_length_m=13.2,
                flow_kg_h=r_data["flow_kg_h"],
                from_node=f"MAIN_SUPP_B{pm['bay']}",
                to_node=f"{rid}_SUPP_SHAFT",
                floor_visibility=(1, 2, 3, 4, 5),
            )
        )
        pipe_segments.append(
            PipeSegmentEdge(
                segment_id=f"{rid}-RETN",
                role="riser_return",
                dn=dn_hi,
                start_xyz_mm=(pm["rx"] + 160.0, pm["ry"], 13850.0),
                end_xyz_mm=(pm["rx"] + 160.0, pm["ry"], -500.0),
                nominal_length_m=13.2,
                flow_kg_h=r_data["flow_kg_h"],
                from_node=f"{rid}_RETN_SHAFT",
                to_node=f"MAIN_RETN_B{pm['bay']}",
                floor_visibility=(1, 2, 3, 4, 5),
            )
        )
        devices.append(
            SpecialtyDeviceNode(
                device_id=f"BAL-{rid}",
                kind="balancing_valve",
                name_zh="自力式平衡阀",
                spec="DN20",
                quantity=1,
                floor=1,
                xyz_mm=(pm["rx"] + 160.0, pm["ry"], -200.0),
                host_segment_id=f"{rid}-RETN",
            )
        )
        devices.append(
            SpecialtyDeviceNode(
                device_id=f"VENT-{rid}",
                kind="air_vent",
                name_zh="自动排气阀",
                spec="DN15",
                quantity=1,
                floor=5,
                xyz_mm=(pm["rx"] - 160.0, pm["ry"], 16150.0),
                host_segment_id=f"{rid}-SUPP",
            )
        )

        # Room radiators on 1F..5F
        sfx = riser_room_suffix[rid]
        for flr in (1, 2, 3, 4, 5):
            fk = f"{flr}F"
            rm_id = f"{flr}{sfx}"
            rm_info = rooms_by_id[rm_id]
            n_sec = r_data["sections_by_floor"][fk]
            grps = tuple(r_data["groups_by_floor"][fk])
            rad_nid = f"RAD-{rm_id}"
            z_flr_m = (flr - 1) * 3.3
            radiators.append(
                RadiatorGroupNode(
                    node_id=rad_nid,
                    floor=flr,
                    room_id=rm_id,
                    room_name=rm_info["name"],
                    riser_id=rid,
                    model="TZ4-6-5",
                    total_sections=n_sec,
                    group_sections=grps,
                    x_mm=pm["rad_x"],
                    y_mm=pm["rad_y"],
                    z_floor_m=z_flr_m,
                )
            )
            pipe_segments.append(
                PipeSegmentEdge(
                    segment_id=f"BR-S-{rm_id}",
                    role="branch_supply",
                    dn="DN15",
                    start_xyz_mm=(pm["rx"] - 160.0, pm["ry"], z_flr_m * 1000.0 + 750.0),
                    end_xyz_mm=(pm["rad_x"], pm["rad_y"], z_flr_m * 1000.0 + 750.0),
                    nominal_length_m=1.8,
                    flow_kg_h=max(25, round(rm_info["q_total_w"] * 0.035)),
                    slope=0.01,
                    slope_direction="to_riser",
                    from_node=f"{rid}_SUPP_SHAFT",
                    to_node=rad_nid,
                    floor_visibility=(flr,),
                )
            )
            pipe_segments.append(
                PipeSegmentEdge(
                    segment_id=f"BR-R-{rm_id}",
                    role="branch_return",
                    dn="DN15",
                    start_xyz_mm=(pm["rad_x"], pm["rad_y"], z_flr_m * 1000.0 + 150.0),
                    end_xyz_mm=(pm["rx"] + 160.0, pm["ry"], z_flr_m * 1000.0 + 150.0),
                    nominal_length_m=1.8,
                    flow_kg_h=max(25, round(rm_info["q_total_w"] * 0.035)),
                    slope=0.01,
                    slope_direction="to_riser",
                    from_node=rad_nid,
                    to_node=f"{rid}_RETN_SHAFT",
                    floor_visibility=(flr,),
                )
            )

    # Corridor radiators: 3 groups x 6 sections = 18 sections per floor (total 15 groups, 90 sections across 1F..5F)
    # Placed on door-free corridor wall segments and connected to L1, L3, L6
    corr_stations = [
        ("C1", "L1", 11000.0, 9260.0),
        ("C2", "L3", 28200.0, 9260.0),
        ("C3", "L6", 48000.0, 9260.0),
    ]
    for flr in (1, 2, 3, 4, 5):
        z_flr_m = (flr - 1) * 3.3
        rm_id = f"{flr}13"
        for c_tag, host_rid, cx, cy in corr_stations:
            rad_nid = f"RAD-{rm_id}-{c_tag}"
            pm = riser_placement_map[host_rid]
            radiators.append(
                RadiatorGroupNode(
                    node_id=rad_nid,
                    floor=flr,
                    room_id=rm_id,
                    room_name="走廊",
                    riser_id=host_rid,
                    model="TZ4-6-5",
                    total_sections=6,
                    group_sections=(6,),
                    x_mm=cx,
                    y_mm=cy,
                    z_floor_m=z_flr_m,
                    is_corridor=True,
                )
            )
            pipe_segments.append(
                PipeSegmentEdge(
                    segment_id=f"BR-S-{rm_id}-{c_tag}",
                    role="branch_supply",
                    dn="DN15",
                    start_xyz_mm=(pm["rx"] - 160.0, pm["ry"], z_flr_m * 1000.0 + 750.0),
                    end_xyz_mm=(cx, cy, z_flr_m * 1000.0 + 750.0),
                    nominal_length_m=3.0,
                    flow_kg_h=17,
                    slope=0.01,
                    slope_direction="to_riser",
                    from_node=f"{host_rid}_SUPP_SHAFT",
                    to_node=rad_nid,
                    floor_visibility=(flr,),
                )
            )
            pipe_segments.append(
                PipeSegmentEdge(
                    segment_id=f"BR-R-{rm_id}-{c_tag}",
                    role="branch_return",
                    dn="DN15",
                    start_xyz_mm=(cx, cy, z_flr_m * 1000.0 + 150.0),
                    end_xyz_mm=(pm["rx"] + 160.0, pm["ry"], z_flr_m * 1000.0 + 150.0),
                    nominal_length_m=3.0,
                    flow_kg_h=17,
                    slope=0.01,
                    slope_direction="to_riser",
                    from_node=rad_nid,
                    to_node=f"{host_rid}_RETN_SHAFT",
                    floor_visibility=(flr,),
                )
            )

    # Supply Main g1..g8 (5F ceiling +16.000m) & Return Main h1..h8 + Total Return Z1 (1F trench -0.500m / -0.650m)
    bay_node_xs = [
        2950.0,   # Bay 0: L13/L14
        6550.0,   # Bay 1: L1/L7
        17600.0,  # Bay 2: L2/L8
        22150.0,  # Bay 3: L3/L9
        36850.0,  # Bay 4: L4/L10
        38150.0,  # Bay 5: L5/L11
        45950.0,  # Bay 6: L6/L12
        56050.0,  # Bay 7: L15/L16
    ]
    g_pts = [0.0, *bay_node_xs]
    for idx, sm in enumerate(c_book["hydraulic_network"]["supply_main_segments"]):
        pipe_segments.append(
            PipeSegmentEdge(
                segment_id=sm["segment_id"],
                role="supply_main",
                dn=sm["dn"],
                start_xyz_mm=(g_pts[idx], 8900.0, 16000.0),
                end_xyz_mm=(g_pts[idx + 1], 8900.0, 16000.0),
                nominal_length_m=sm["length_m"],
                flow_kg_h=sm["flow_kg_h"],
                slope=0.003,
                slope_direction="east",
                from_node="THERMAL_ENTRANCE" if idx == 0 else f"MAIN_SUPP_B{idx - 1}",
                to_node=f"MAIN_SUPP_B{idx}",
                floor_visibility=(5,),
            )
        )

    h_pts = [*bay_node_xs, 58600.0]
    for idx, rm in enumerate(c_book["hydraulic_network"]["return_main_segments"]):
        if rm["kind"] == "return_main":
            pipe_segments.append(
                PipeSegmentEdge(
                    segment_id=rm["segment_id"],
                    role="return_main",
                    dn=rm["dn"],
                    start_xyz_mm=(h_pts[idx], 8450.0, -500.0),
                    end_xyz_mm=(h_pts[idx + 1], 8450.0, -500.0),
                    nominal_length_m=rm["length_m"],
                    flow_kg_h=rm["flow_kg_h"],
                    slope=0.003,
                    slope_direction="east",
                    from_node=f"MAIN_RETN_B{idx}",
                    to_node=f"MAIN_RETN_B{idx + 1}" if idx < 7 else "EAST_TURN",
                    floor_visibility=(1,),
                )
            )
        else:  # Z1 total return main folding back east -> west
            pipe_segments.append(
                PipeSegmentEdge(
                    segment_id=rm["segment_id"],
                    role="total_return_main",
                    dn=rm["dn"],
                    start_xyz_mm=(58600.0, 7880.0, -650.0),
                    end_xyz_mm=(0.0, 7880.0, -650.0),
                    nominal_length_m=rm["length_m"],
                    flow_kg_h=rm["flow_kg_h"],
                    slope=0.003,
                    slope_direction="west",
                    from_node="EAST_TURN",
                    to_node="THERMAL_ENTRANCE",
                    floor_visibility=(1,),
                )
            )

    # Core plant equipment
    devices.extend(
        [
            SpecialtyDeviceNode("DEV-ENTRANCE", "thermal_entrance", "热力入口成套装置", "热量表DN50+过滤器DN65×2+自力式压差阀DN50", 1, 1, (-2200.0, 8400.0, -500.0)),
            SpecialtyDeviceNode("DEV-PUMPS", "circulating_pump", "立式变频管道循环水泵", "Q=6.3m³/h, H=6.0m, P=0.55kW (一用一备)", 2, 1, (-1800.0, 7880.0, -650.0)),
            SpecialtyDeviceNode("DEV-EXPTANK", "expansion_tank", "方形高位膨胀水箱", "有效容积 0.15m³ (700×700×600, 底标高+18.000m)", 1, 5, (-2600.0, 12000.0, 18000.0)),
            SpecialtyDeviceNode("DEV-COMP-S1", "square_compensator", "供水干管方形补偿器", "ΔL=25mm", 2, 5, (17600.0, 8900.0, 16000.0)),
            SpecialtyDeviceNode("DEV-VENT-MAIN", "air_vent", "干管最高点自动排气阀", "DN15", 1, 5, (56050.0, 8900.0, 16200.0)),
            SpecialtyDeviceNode("DEV-DRAIN-MAIN", "drain_valve", "首层地沟最低点泄水阀", "DN20", 2, 1, (58600.0, 7880.0, -650.0)),
        ]
    )

    schedule_entries = [
        ScheduleEntry(1, "末端设备", "铸铁四柱760型散热器", "TZ4-6-5 (0.5MPa, q=79.8/84.5W)", "片/组", "2049 / 155", "窗下明装；房间1959片+走廊90片"),
        ScheduleEntry(2, "动力设备", "立式管道循环水泵", "Q=6.3m³/h, H=6.0m, P=0.55kW", "台", "2", "一用一备，配变频器及减振软接"),
        ScheduleEntry(3, "定压设备", "方形高位膨胀水箱", "Ve=0.15m³ (700×700×600)", "台", "1", "屋顶水箱间(+18.000m)，含浮球阀"),
        ScheduleEntry(4, "入口装置", "超声波热量表", "DN50, qp=6.0m³/h, Δp≈12kPa", "台", "1", "首层西端热力入口"),
        ScheduleEntry(5, "入口装置", "自力式压差控制阀", "DN50, 设定压差 20kPa", "只", "1", "首层热力入口回水总管"),
        ScheduleEntry(6, "入口装置", "Y型水过滤器", "DN65, 60目不锈钢滤网", "只", "2", "热力入口供、回水各1只"),
        ScheduleEntry(7, "入口阀门", "法兰闸阀及橡胶软接头", "DN65 (闸阀4只 + 软接2只)", "套", "1", "热力入口及水泵进出口"),
        ScheduleEntry(8, "入口仪表", "工业温度计及压力表", "0～100℃×2支；0～1.0MPa×2只", "套", "1", "热力入口供回水监测"),
        ScheduleEntry(9, "水力平衡", "自力式流量/压差平衡阀", "DN20 (可调压降0～1.5kPa)", "只", "16", "L1～L16各立管根部(配检修阀)"),
        ScheduleEntry(10, "末端调节", "直通型散热器恒温控制阀", "DN15, PN10", "只", "155", "每组散热器供水支管"),
        ScheduleEntry(11, "末端调节", "散热器回水锁闭调节阀", "DN15, PN10", "只", "155", "每组散热器回水支管(补表6-3漏项)"),
        ScheduleEntry(12, "排气装置", "自动排气阀及手动放风阀", "DN15自动17只；手动放风155只", "套", "1", "干管高点1+立管顶16+每组散热器"),
        ScheduleEntry(13, "泄水补偿", "方形补偿器及泄水阀/丝堵", "补偿器2个；DN20泄水阀2只", "套", "1", "供回水干管热补偿及地沟低点泄水"),
        ScheduleEntry(14, "管道管材", "焊接/镀锌钢管", "DN65～DN15 (符合GB/T 3091)", "批", "按施工图", "干管约165.6m,立管422m,支管465m"),
        ScheduleEntry(15, "绝热材料", "离心玻璃棉管壳(铝箔外护)", "δ=40mm, λ=0.045W/(m·K)", "m", "165.6(表列120)", "顶层吊顶及首层地沟干管保温"),
    ]

    design_notes = [
        "1. 设计依据：《民用建筑供暖通风与空气调节设计规范》(GB 50736-2012)、《公共建筑节能设计标准》(GB 50189-2015)、《暖通空调制图标准》(GB/T 50114-2010)、《建筑给水排水及采暖工程施工质量验收规范》(GB 50242-2016)及标准图集 17K408。",
        "2. 热源与系统形式：热媒由校区换热站提供 75℃/50℃ 低温软化热水，工作压力≤0.4MPa。本工程采用机械循环、垂直双管、上供下回、同程式热水供暖系统。供水干管敷设于五层走廊吊顶内（中心标高+16.000m），回水干管及同程折返总回水管（Z1，DN65）同向敷设于首层走廊地沟内（中心标高分别为-0.500m、-0.650m）。",
        "3. 散热器选型与安装：全部选用内腔无砂铸铁四柱760型散热器（TZ4-6-5），标准散热量 129W/片，设计工况单片散热量 79.8W/片（18℃房间）及 84.5W/片（16℃辅助房间）。除走廊靠内墙明装外，其余均沿外墙窗下明装，同侧上进下出；底距地 150mm，背距墙 50mm（卫生间落地支腿加高 100mm）。单组超过20片时分2组串联（组间 DN20 短管连接）。",
        "4. 阀门与调控：每组散热器供水支管设 DN15 直通恒温控制阀，回水支管设 DN15 锁闭阀，上部设手动放风阀。L1～L16 各立管顶端设 DN15 自动排气阀及检修阀，根部设 DN20 自力式平衡阀、闸阀及泄水丝堵；最不利立管 L3 平衡阀全开，其余立管按计算压降（115～1078Pa）初调节。",
        "5. 管道坡度、补偿与保温：供水干管坡度 i=0.003 坡向最高排气点，回水干管及总回水管 i=0.003 坡向首层入口泄水点，散热器支管 i=0.01 坡向立管。干管设方形补偿器及固定支架吸收热伸长（ΔL=45mm）。吊顶及地沟内干管采用 40mm 厚铝箔离心玻璃棉管壳保温，室内明装立支管不保温；施工完毕须做 0.6MPa 水压试验及系统冲洗。",
    ]

    discrepancy_short = [
        {"id": "DISC-01", "summary_short": "气象参数记录：计算书1.1节写兰州市，1.4节表1-3及全书计算实取西安市(tw=-3.4℃)，本图严格沿用计算书实算数据。"},
        {"id": "DISC-02", "summary_short": "天正底图复核：原始DWG经天正二进制还原实长59.0m、南侧设双楼梯、北端为文印/档案室、2F南中为大厅挑空；计算书1.7节简化为57.6m等开间。本图完整保留原始DWG真实底图并按柱跨落位L1～L16，施工前应复核北端角房采暖及2F挑空区203/204室调整。"},
        {"id": "DISC-03", "summary_short": "片数构成核实：表4-4立管房间合计1959片(140组)+5层走廊90片(15组)=全楼2049片(155组)，平面图、轴测图与统计表完全一致。"},
        {"id": "DISC-05", "summary_short": "材料表补齐：已将正文及表6-2明确的回水锁闭阀(155只)、方形补偿器(2个)、入口压差阀/过滤器及干管实算保温长165.6m完整纳入材料表。"},
    ]

    model = HeatingNetworkModel(
        schema="hvac-network-model/v1",
        project_name="某综合楼供暖工程",
        organization="西安工程大学建筑环境与能源应用工程专业供热工程课程设计",
        advisors=b_model["title_block_template"]["advisors"],
        design_standard="GB/T 50114-2010",
        parameters={
            "system_type": "垂直双管、上供下回、同程式、机械循环热水供暖系统",
            "supply_temp_c": 75.0,
            "return_temp_c": 50.0,
            "outdoor_temp_c": -3.4,
            "heated_area_m2": 3927.6,
            "gross_area_m2": 4838.4,
            "total_heat_load_w": 148646,
            "total_heat_load_kw": 148.646,
            "design_flow_kg_h": 5201,
            "most_unfavorable_loop": "L3",
            "most_unfavorable_dp_kpa": 21.63,
            "total_radiator_sections": 2049,
            "total_radiator_groups": 155,
            "radiator_code": "TZ4-6-5",
            "radiator_model_short": "TZ4-6-5内腔无砂铸铁四柱760型散热器",
            "parameter_table_rows": [
                ["建筑规模", "地上5层(无地下室)，层高3.3m，建筑高度16.5m"],
                ["建筑面积", "总建筑面积 4838.4 m²；采暖净面积 3927.6 m²"],
                ["室外计算温度", "tw = -3.4 ℃ (采用计算书表1-3实算值；平均风速1.8m/s)"],
                ["室内设计温度", "办公室/会议室/值班室 18℃；门厅/走廊/卫生间 16℃"],
                ["热媒参数", "75℃/50℃ 低温软化热水 (Δt=25K，工作压力≤0.4MPa)"],
                ["设计热负荷", "Q = 148.646 kW (面积热指标 37.8 W/m²)"],
                ["设计循环流量", "G = 5201 kg/h (5.20 t/h)"],
                ["系统形式", "垂直双管、上供下回、同程式、机械循环 (L1～L16)"],
                ["最不利环路", "L3 立管环路，总阻力 21.63 kPa (并联不平衡率≤5.0%)"],
                ["定压及保温", "屋顶高位膨胀水箱(Ve=0.15m³)；干管40mm玻璃棉保温"],
            ],
            "sheet_notes": {
                "ground_1f": [
                    "1. 本图尺寸以毫米(mm)计，标高以米(m)计；首层共设散热器 31 组、合计 441 片（含房间 423 片及走廊 3组×6片=18片），型号均为 TZ4-6-5 铸铁四柱760型。",
                    "2. 首层走廊地沟内同向敷设回水干管（h1～h8，DN25→DN65，标高-0.500m）及同程折返总回水管（Z1，DN65，标高-0.650m），坡度 i=0.003 坡向西端热力入口泄水点。",
                    "3. 热力入口设于首层西端（含 DN50 热量表、DN65 过滤器×2、DN50 自力式压差控制阀及一用一备变频管道泵）；L1～L16 立管根部均设 DN20 自力式平衡阀、闸阀及泄水丝堵。",
                ],
                "standard_2_4f": [
                    "1. 本图合并表达二至四层标准层供暖平面；二层、三层、四层对应房间散热器计算片数相同：每层均为 31 组、389 片（含房间 371 片及走廊 3组×6片=18片）。",
                    "2. 图中标注『2～4F:a+b片』表示二层、三层、四层每层各装设该组/串联双组片数（TZ4-6-5型），供回水支管均为 DN15，分别设 DN15 温控阀及锁闭调节阀。",
                    "3. 审查注记：原始天正建筑图中二层南侧 4～6 轴为首层大厅挑空区（三、四层为办公室），本次严格保留计算书 203/204 室计算结果未擅改，施工复核时应调整该两处落位。",
                ],
                "top_5f": [
                    "1. 五层（顶层）共设散热器 31 组、合计 441 片（含房间 423 片及走廊 3组×6片=18片），型号均为 TZ4-6-5 铸铁四柱760型，窗下明装（同侧上进下出）。",
                    "2. 五层走廊吊顶内敷设供水干管（g1～g8，DN65→DN25，中心标高+16.000m，坡度 i=0.003），设方形补偿器 2 个及固定支架，干管最高点及 L1～L16 立管顶均设 DN15 自动排气阀。",
                    "3. 屋顶水箱间设方形高位膨胀水箱 1 台（有效容积 Ve=0.15m³，700×700×600，箱底标高+18.000m），膨胀管引下接至首层循环水泵入口定压。",
                ],
            },
        },
        building_grid={
            "building_length_mm": 59000.0,
            "building_width_mm": 16800.0,
            "floors": {
                fk: {
                    k: v
                    for k, v in finfo.items()
                    if k not in {"walls", "openings", "stairs", "room_labels", "other_labels"}
                }
                for fk, finfo in b_model["floors"].items()
            },
        },
        risers=risers,
        radiators=radiators,
        pipe_segments=pipe_segments,
        devices=devices,
        schedule_entries=schedule_entries,
        design_notes=design_notes,
        discrepancy_notes=discrepancy_short,
    )

    out_json = CASE_DIR / "intermediate/network_model/heating_network_model.json"
    model.save_json(out_json)
    return model


def run_full_pipeline() -> dict[str, Any]:
    model = build_unified_network_model()
    topo_check = validate_heating_network_model(model)
    if not topo_check["valid"]:
        raise RuntimeError(f"Unified heating network topology failed validation: {topo_check}")

    base_dxf = CASE_DIR / "intermediate/building_model/2某综合楼_converted.dxf"
    dxf_dir = CASE_DIR / "output/dxf"
    dwg_dir = CASE_DIR / "output/dwg"
    pdf_dir = CASE_DIR / "output/pdf"
    prev_dir = CASE_DIR / "output/previews"

    sheets_cfg = [
        ("plan_1f", "暖施-01", "首层供暖平面图", "暖施-01_首层供暖平面图"),
        ("plan_2_4f", "暖施-02", "二至四层供暖平面图", "暖施-02_二至四层供暖平面图"),
        ("plan_5f", "暖施-03", "五层供暖平面图", "暖施-03_五层供暖平面图"),
        ("axonometric", "暖施-04", "供暖系统轴测图", "暖施-04_供暖系统轴测图"),
        ("notes_schedule", "暖施-05", "设计说明及设备材料表", "暖施-05_设计说明及设备材料表"),
    ]

    generated_meta: dict[str, dict[str, Any]] = {}
    sheet_dxf_map: dict[str, Path] = {}

    generated_meta["plan_1f"] = generate_hvac_floor_plan_sheet(
        model, base_dxf, dxf_dir / "暖施-01_首层供暖平面图.dxf", plan_mode="ground_1f", drawing_no="暖施-01", sheet_title="首层供暖平面图"
    )
    generated_meta["plan_2_4f"] = generate_hvac_floor_plan_sheet(
        model, base_dxf, dxf_dir / "暖施-02_二至四层供暖平面图.dxf", plan_mode="standard_2_4f", drawing_no="暖施-02", sheet_title="二至四层供暖平面图"
    )
    generated_meta["plan_5f"] = generate_hvac_floor_plan_sheet(
        model, base_dxf, dxf_dir / "暖施-03_五层供暖平面图.dxf", plan_mode="top_5f", drawing_no="暖施-03", sheet_title="五层供暖平面图"
    )
    generated_meta["axonometric"] = generate_hvac_axonometric_sheet(
        model, dxf_dir / "暖施-04_供暖系统轴测图.dxf", drawing_no="暖施-04", sheet_title="供暖系统轴测图（正面斜二测）"
    )
    generated_meta["notes_schedule"] = generate_hvac_notes_and_schedule_sheet(
        model, dxf_dir / "暖施-05_设计说明及设备材料表.dxf", drawing_no="暖施-05", sheet_title="供暖设计施工说明、图例及主要设备材料表"
    )

    for key, _, _, _ in sheets_cfg:
        sheet_dxf_map[key] = Path(generated_meta[key]["dxf_path"])

    # Run automated engineering + geometry + font audit
    b_model = json.loads((CASE_DIR / "intermediate/building_model/building_model.json").read_text(encoding="utf-8"))
    audit_rep = audit_hvac_drawing_set(
        model,
        sheet_dxf_map,
        original_dwg_path=CASE_DIR / "input/2某综合楼.dwg",
        expected_original_dwg_sha256=b_model["source_sha256"],
    )
    (CASE_DIR / "validation/hvac_audit_report.json").write_text(
        json.dumps(audit_rep, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # Export PDF (B&W print standard), PNG (both CAD color and B&W print), and verified AC1032 DWG!
    pdf_files: list[Path] = []
    dwg_exports: dict[str, Any] = {}
    if dwg_dir.is_dir():
        for old_dwg in dwg_dir.glob("*.dwg"):
            old_dwg.unlink()
    for key, dno, _, stem in sheets_cfg:
        meta = generated_meta[key]
        dxf_p = Path(meta["dxf_path"])
        bnds = tuple(meta["sheet_bounds_mm"])
        psize = tuple(meta["paper_size_mm"])

        bw_pdf = pdf_dir / f"{stem}.pdf"
        bw_png = prev_dir / f"{stem}_bw_print.png"
        col_png = prev_dir / f"{stem}_color.png"

        export_hvac_sheet_pdf_png(dxf_p, bw_pdf, bw_png, bounds=bnds, paper_size_mm=psize, color_mode="monochrome", dpi=200)
        export_hvac_sheet_pdf_png(dxf_p, None, col_png, bounds=bnds, paper_size_mm=psize, color_mode="color", dpi=200)
        pdf_files.append(bw_pdf)

        dwg_res = convert_dxf_to_dwg_verified(dxf_p, dwg_dir, output_stem=stem)
        dwg_exports[key] = dwg_res

    merged_pdf = merge_pdf_sheets(pdf_files, pdf_dir / "某综合楼供暖工程施工图册_全套合并.pdf")

    # Also render zoomed high-detail inspection crops for visual review!
    f1_bounds = b_model["floors"]["1F"]["building_origin_mm"]
    f5_bounds = b_model["floors"]["5F"]["building_origin_mm"]
    export_hvac_sheet_pdf_png(
        sheet_dxf_map["plan_1f"],
        None,
        prev_dir / "crop_01_1f_west_entrance_and_risers.png",
        bounds=(f1_bounds[0] - 9800.0, f1_bounds[1] - 2800.0, f1_bounds[0] + 25500.0, f1_bounds[1] + 19500.0),
        paper_size_mm=(420.0, 297.0),
        color_mode="color",
        dpi=220,
    )
    export_hvac_sheet_pdf_png(
        sheet_dxf_map["plan_5f"],
        None,
        prev_dir / "crop_03_5f_tank_and_supply_main.png",
        bounds=(f5_bounds[0] - 9800.0, f5_bounds[1] - 2800.0, f5_bounds[0] + 25500.0, f5_bounds[1] + 19500.0),
        paper_size_mm=(420.0, 297.0),
        color_mode="color",
        dpi=220,
    )
    export_hvac_sheet_pdf_png(
        sheet_dxf_map["axonometric"],
        None,
        prev_dir / "crop_04_axon_west_half_detail.png",
        bounds=(35.0, 100.0, 620.0, 720.0),
        paper_size_mm=(420.0, 320.0),
        color_mode="color",
        dpi=220,
    )

    summary = {
        "topology_valid": topo_check["valid"],
        "audit_overall_passed": audit_rep["overall_passed"],
        "audit_error_count": audit_rep["error_count"],
        "audit_warning_count": audit_rep["warning_count"],
        "sheet_text_overlaps": {k: v["text_overlap_count"] for k, v in audit_rep["sheets"].items()},
        "dwg_roundtrip_status": {k: (v.get("status"), v.get("roundtrip_verified")) for k, v in dwg_exports.items()},
        "merged_pdf": str(merged_pdf),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return summary


if __name__ == "__main__":
    run_full_pipeline()
