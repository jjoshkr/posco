"""python -m pytest dye_color_matching/tests -q  (저장소 루트에서) 또는 cd dye_color_matching && python -m pytest -q"""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import numpy as np
from cmysim.config import SystemConfig, PUMP_IDS, rig_prominent_feeder
from cmysim import optics
from cmysim.process import dose_volumes, Reactor
from cmysim.hardware import GammaXPump, PumpChannel
from cmysim.control import plan_doses, Recipe
from cmysim.experiment import run_once, make_recipe
from cmysim.nodes import SimPlant, SimHAL, IONode, Bus


def test_optics_roundtrip():
    cfg = SystemConfig(); cam = cfg.camera
    c = np.array([20.0, 8.0, 15.0])
    rgb = optics.conc_to_rgb8(cam.E, cam.I0, c, cam.gamma, cam.glare)
    c_hat = optics.rgb8_to_conc(cam.E, cam.I0, rgb, cam.gamma, cam.glare)
    assert np.allclose(c, c_hat, atol=0.6)          # 8비트 양자화 한계 안
    assert optics.nnls3(cam.E, np.zeros(3)).sum() == 0


def test_delta_e2000_known_pair():
    # Sharma 테스트 데이터 1번 (Lab) 은 sRGB 경로라 직접 못 쓰므로 동일색=0, 흑백=큰 값만 확인
    assert optics.delta_e2000([100, 150, 200], [100, 150, 200]) == 0.0
    assert optics.delta_e2000([0, 0, 0], [255, 255, 255]) > 90


def test_dose_volume_mass_balance():
    c_t = np.array([30.0, 10.0, 25.0]); c_s = np.array([1000.0, 1000.0, 1000.0]); V0 = 2000.0
    V = dose_volumes(V0, c_t, c_s)
    r = Reactor(SystemConfig().reactor)
    for j in range(3):
        r.add(j, V[j], c_s[j])
    assert np.allclose(r.c_true, c_t, rtol=1e-9)


def test_pump_curve_and_fault():
    rng = np.random.default_rng(0)
    p = GammaXPump(SystemConfig().pump, rng, "P-101")
    assert p.spm_from_mA(4.0) == 0.0 and p.spm_from_mA(19.6) == 200.0
    assert abs(p.spm_from_mA(12.0) - 200 * (12 - 4.4) / 15.2) < 1e-9
    p.s.paused = False
    vol = []
    for _ in range(600):                          # 60 s @ 19.6 mA → 200 스트로크 ≈ 38 mL
        p.step(19.6, 0.1, True, vol.append)
    assert 195 <= p.s.strokes_total <= 201 and abs(sum(vol) - 38.0) < 1.5
    p.step(2.0, 0.1, True, vol.append)            # 3.8 mA 아래 → 알람
    assert p.s.fault.startswith("SIGNAL")


def test_dac_chain_calibration():
    cfg = SystemConfig()
    ch = PumpChannel(cfg.dac, gain_err=0.015); ch.enable(True)
    assert abs(ch.set_mA(12.0) - 12.18) < 0.03     # 교정 전 +1.5 %
    ch.calibrate_two_point(lambda: ch.actual_mA)
    assert abs(ch.set_mA(12.0) - 12.0) < 0.01


def test_interlock_valve_closed():
    cfg = SystemConfig(); plant = SimPlant(cfg); bus = Bus(); io = IONode(cfg, SimHAL(plant), bus)
    bus.send_cmd(dict(cmd="arm")); bus.send_cmd(dict(cmd="run_enable", on=True))
    bus.send_cmd(dict(cmd="pump", id="P-101", mA=12.0))     # 밸브 안 열고 펌프
    io.tick(0.1)
    assert io.cmd_mA["P-101"] == 0.0 and any("INTERLOCK" in a[1] for a in io.alarms)


def test_watchdog_goes_safe():
    cfg = SystemConfig(); plant = SimPlant(cfg); bus = Bus(); io = IONode(cfg, SimHAL(plant), bus)
    bus.send_cmd(dict(cmd="arm")); bus.send_cmd(dict(cmd="run_enable", on=True))
    bus.send_cmd(dict(cmd="valve", id="XV-101", open=True)); bus.send_cmd(dict(cmd="pump", id="P-101", mA=12.0))
    io.tick(0.1); assert io.mode == "RUN" and io.cmd_mA["P-101"] == 12.0
    io.tick(1.5)                                   # 하트비트 없음
    assert io.mode == "SAFE" and io.cmd_mA["P-101"] == 0.0 and not plant.run_enabled


def test_closed_loop_reaches_target():
    cfg = SystemConfig(seed=1)
    rec, _ = make_recipe(cfg, "#5A8F7B", dose_minutes=1.0)
    res = run_once(cfg, rec, 400.0)
    assert res["matched"] and res["dE2000_true"] < 1.5 and res["io_mode"] == "SAFE"
    assert np.allclose(res["c_true"], res["c_target"], atol=0.5)


def test_closed_loop_trims_stock_error():
    """스톡이 라벨보다 묽을 때(900 mg/L) open 은 빗나가고 closed 는 트림으로 맞춘다."""
    cfg = SystemConfig(seed=2)
    rec, _ = make_recipe(cfg, "#5A8F7B", dose_minutes=1.0)
    faults = ["stock_conc:P-101=900", "stock_conc:P-103=920"]
    ro = run_once(cfg, Recipe(**{**rec.__dict__, "mode": "open"}), 400.0, faults=faults)
    rc = run_once(cfg, rec, 600.0, faults=faults)
    assert ro["dE2000_true"] > 1.5 and rc["dE2000_true"] < 1.5 and rc["trims"] >= 1


def test_tank_empty_stops_pump_and_dose_times_out():
    cfg = SystemConfig(seed=3)
    rec, _ = make_recipe(cfg, "#5A8F7B", dose_minutes=1.0)
    res = run_once(cfg, rec, 400.0, faults=["tank_empty:P-101@10"])
    assert any("NO_STROKE P-101" in a[1] for a in res["alarms"]) and res["aborted"].startswith("DOSE timeout")
    assert res["tank_mL"][0] <= cfg.tanks[0].low_level_mL + 0.01 and not res["matched"]


# ---------------- 실제 카메라 코드 (하드웨어 없이 검증 가능한 부분)
from cmysim.camera import CameraBase, CameraSettings, fit_E, Calibration, code_to_linear


class FakeCamera(CameraBase):
    """optics 모델로 만든 가짜 프레임을 내는 카메라 (RealSense 자리)."""
    def __init__(self, s, E, I0, c, noise=0.0, seed=0):
        super().__init__(s); self.E, self.I0, self.c, self.noise = E, I0, np.asarray(c, float), noise
        self.rng = np.random.default_rng(seed)
        yy, xx = np.mgrid[0:s.height, 0:s.width]
        self.vig = 1 - 0.1 * (((xx - s.width / 2) / s.width) ** 2 + ((yy - s.height / 2) / s.height) ** 2)

    def start(self): return self
    def stop(self): pass
    def _grab(self):
        I = optics.absorbance_to_linear(self.E @ self.c, self.I0)[None, None, :] * self.vig[:, :, None]
        I = I + self.rng.normal(0, self.noise, I.shape)
        return optics.linear_to_code(I, 2.2).astype(np.uint8)


def test_camera_pixelwise_reference_corrects_vignetting(tmp_path):
    cfg = SystemConfig(); E, I0 = cfg.camera.E, cfg.camera.I0
    s = CameraSettings(width=64, height=48, roi=[8, 8, 48, 32], ref_path=str(tmp_path / "ref.npy"))
    cam = FakeCamera(s, E, I0, [0, 0, 0], noise=0.004)
    cam.capture_reference(n=5, delay=0)
    cam.c = np.array([20.0, 8.0, 15.0])
    _, A, _ = cam.average(n=5, delay=0)
    c_hat = optics.nnls3(E, A)
    assert np.allclose(c_hat, cam.c, atol=0.8)
    assert cam.roi_rgb8().shape == (3,) and cam.roi_crop().shape == (32, 48, 3)


def test_fit_E_recovers_matrix(tmp_path):
    cfg = SystemConfig(); E, I0 = cfg.camera.E, cfg.camera.I0
    s = CameraSettings(width=32, height=32, roi=[4, 4, 24, 24], ref_path=str(tmp_path / "ref.npy"))
    cam = FakeCamera(s, E, I0, [0, 0, 0], noise=0.002); cam.capture_reference(n=5, delay=0)
    samples = []
    for j, d in enumerate("CMY"):
        for conc in (5, 10, 15, 20):
            cam.c = np.eye(3)[j] * conc
            _, A, sd = cam.average(n=3, delay=0)
            samples.append(dict(dye=d, conc=conc, A=A.tolist(), rgb=[0, 0, 0], std=sd.tolist()))
    E_fit, rep = fit_E(samples)
    assert np.allclose(E_fit, E, atol=0.0015)
    assert all(min(r["r2"][k] for k in range(3) if E[k, "CMY".index(d)] > 0.01) > 0.99 for d, r in rep.items())
    cal = Calibration(E=E_fit.tolist(), I0=I0.tolist()); cal.save(tmp_path / "cal.json")
    cfg2 = Calibration.load(tmp_path / "cal.json").apply_to(SystemConfig())
    assert np.allclose(cfg2.camera.E, E_fit)


def test_controller_accepts_absorbance_directly():
    from cmysim.control import Controller
    cfg = SystemConfig(); rec, _ = make_recipe(cfg, "#5A8F7B")
    ctl = Controller(cfg, rec)
    c = np.array([10.0, 5.0, 7.0])
    rgb = optics.conc_to_rgb8(cfg.camera.E, cfg.camera.I0, c, 2.2, cfg.camera.glare)
    ctl.estimate(rgb, A=cfg.camera.E @ c)
    assert np.allclose(ctl.c_hat, c, atol=1e-6)
    assert code_to_linear(255, 0) == 1.0 and abs(code_to_linear(128, 2.2) - (128 / 255) ** 2.2) < 1e-12


def test_dataset_recorder_accepts_real_frame(tmp_path):
    from cmysim.vision import DatasetRecorder
    cfg = SystemConfig(); plant = SimPlant(cfg)
    rec = DatasetRecorder(tmp_path / "ds", plant.camera, every_s=0.0)
    frame = np.full((48, 64, 3), 120, np.uint8)
    rec.maybe_record(0.0, None, np.zeros(3), None, np.array([120, 120, 120]), np.array([90, 143, 123]), 10.0, "real", image=frame)
    rec.close()
    assert (tmp_path / "ds/images/real_00000.png").stat().st_size > 100
    assert '"c_true": null' in (tmp_path / "ds/index.jsonl").read_text()


# ---------------- I/O 노드 실제 보드 층 (가짜 daqhats 로 핀 배정·안전 순서 검증)
import importlib
import fake_daqhats as fdh
from cmysim.daqhats_hal import DaqHatsHAL, IOConfig


def _hal():
    fdh.LOG.clear()
    return DaqHatsHAL(IOConfig(ai_average=1), daqhats_module=fdh)


def test_daqhats_boot_is_failsafe():
    hal = _hal()
    b1, b2 = hal.b["mcc152#1"], hal.b["mcc152#2"]
    assert b1.ao == [0.0, 0.0] and b2.ao == [0.0, 0.0]
    for b in (b1, b2):
        assert b.direction[0] == 0 and b.pin_level(0) == 1          # OD(A) 출력, High = 꺼짐
        assert b.direction[2] == 0 and b.pin_level(2) == 1          # OD(B)
        assert b.direction[1] == 1 and b.direction[3] == 1          # EF 입력
        assert b.direction[4] == 0 and b.pin_level(4) == 0          # 밸브 OFF
    assert b2.pin_level(5) == 0                                     # RUN_ENABLE OFF
    # AO 0 V 가 OD 방향 전환보다 먼저
    ops = [(e[0], e[1]) for e in fdh.LOG]
    assert ops.index((0, "ao_all")) < ops.index((0, "cfg"))
    assert hal.b["mcc134"].types[0] == fdh.TcTypes.TYPE_K


def test_daqhats_pump_valve_mapping():
    hal = _hal()
    b1, b2, adc = hal.b["mcc152#1"], hal.b["mcc152#2"], hal.b["mcc118"]
    hal.pump_set_mA("P-102", 12.0)
    assert abs(b1.ao[1] - 12.0 / 4.016) < 1e-9 and b1.ao[0] == 0.0
    hal.pump_enable("P-102", True);  assert b1.pin_level(2) == 0        # OD(B) Low = 출력 켜짐
    hal.pump_enable("P-102", False); assert b1.pin_level(2) == 1
    hal.pump_set_mA("P-103", 24.0); assert b2.ao[0] == 5.0              # 클립
    hal.valve("XV-103", True);  assert b2.pin_level(4) == 1
    hal.valve("XV-101", True);  assert b1.pin_level(4) == 1 and b1.pin_level(5) == 0
    hal.run_enable(True);       assert b2.pin_level(5) == 1
    hal.stirrer_set_mA(12.0);   assert abs(b2.ao[1] - 12.0 / 4.016) < 1e-9 and b2.pin_level(2) == 0
    adc.volts[1] = 3.0                                                  # 12 mA × 250 Ω
    assert abs(hal.read_feedback_mA("P-101") - 12.0) < 1e-9
    adc.volts[0] = 1.0 + 4.0 * 7.0 / 14.0                               # pH 7 → 12 mA → 3 V
    assert abs(hal.read_ph() - 7.0) < 1e-9
    adc.volts[4] = 1.0 + 4.0 * 0.3                                      # 3 bar → 8.8 mA → 2.2 V
    assert abs(hal.read_pressure_bar() - 3.0) < 1e-9
    b1.inputs[1] = 0
    assert hal.read_ef_faults() == {"P-101": True, "P-102": False, "P-103": False, "STIRRER": False}
    hal.b["mcc134"].temps[0] = fdh.mcc134.OPEN_TC_VALUE
    assert hal.read_temp_C() != hal.read_temp_C()                       # NaN


def test_daqhats_close_order_and_calibration():
    hal = _hal()
    hal.run_enable(True); hal.valve("XV-102", True); hal.pump_enable("P-101", True); hal.pump_set_mA("P-101", 15.0)
    fdh.LOG.clear(); hal.close()
    b1, b2 = hal.b["mcc152#1"], hal.b["mcc152#2"]
    assert fdh.LOG[0] == (1, "dio", 5, 0)                               # RUN_ENABLE 먼저
    assert b1.ao[0] == 0.0 and b1.pin_level(0) == 1 and b1.pin_level(5) == 0 and b2.pin_level(5) == 0
    # 2점 교정: 실제 체인이 +2 % 많이 낸다고 가정
    hal2 = _hal()
    slope, gain, offset = hal2.calibrate_pump_channel("P-101", lambda: hal2.b["mcc152#1"].ao[0] * 4.016 * 1.02, settle=0)
    assert abs(slope - 1.02) < 1e-9
    hal2.pump_set_mA("P-101", 12.0)
    assert abs(hal2.b["mcc152#1"].ao[0] * 4.016 * 1.02 - 12.0) < 1e-6


def test_ionode_on_daqhats_hal_with_loopback():
    """IONode 가 진짜 HAL 위에서 arm → 밸브 → dose 를 수행하고, 피드백 루프백으로 스트로크를 세는지."""
    hal = _hal()
    cfg = SystemConfig(); bus = Bus(); io = IONode(cfg, hal, bus)
    b1, adc = hal.b["mcc152#1"], hal.b["mcc118"]
    assert b1.pin_level(0) == 1 and b1.pin_level(5) == 0
    bus.send_cmd(dict(cmd="arm")); bus.send_cmd(dict(cmd="run_enable", on=True))
    bus.send_cmd(dict(cmd="valve", id="XV-101", open=True)); bus.send_cmd(dict(cmd="dose", id="P-101", mA=12.0, strokes=10))
    t = 0.0
    for _ in range(200):
        t += 0.1
        # 펌프 옵션 C 루프백: OD 켜지고 mA 가 걸리면 100 spm 에 해당하는 12 mA 피드백 (3 V)
        adc.volts[1] = 3.0 if (b1.pin_level(0) == 0 and b1.ao[0] > 0) else 1.0
        bus.send_cmd(dict(cmd="heartbeat"))
        io.tick(t)
        if io.dose_target["P-101"] is None and io.strokes["P-101"] > 0:
            break
    assert 10 <= io.strokes["P-101"] < 11.5                             # 계획 10 스트로크 (한 틱 지연 허용)
    assert b1.ao[0] == 0.0 and b1.pin_level(0) == 1                     # 끝나면 0 mA + OD High
    assert io.mode == "RUN" and b1.pin_level(4) == 1                    # 밸브는 AI 노드가 닫을 때까지 열림
    io.tick(t + 2.0)                                                    # 하트비트 끊김
    assert io.mode == "SAFE" and b1.pin_level(4) == 0 and hal.b["mcc152#2"].pin_level(5) == 0


# ---------------- YOLO 데이터셋 파이프라인 (ultralytics 없이 검증 가능한 부분)
def test_recorder_bubble_labels_and_prepare(tmp_path):
    from cmysim.yolo_train import main as ymain
    import json as _json
    cfg = SystemConfig(seed=5); rec, _ = make_recipe(cfg, target_cmy=[20, 8, 15], dose_minutes=0.5)
    run_once(cfg, rec, 120.0, dataset_dir=tmp_path / "ds/run00", run_id="run00")
    labels = list((tmp_path / "ds/run00/labels").glob("*.txt"))
    assert labels
    txt = "\n".join(l.read_text() for l in labels)
    classes = {int(line.split()[0]) for line in txt.splitlines() if line.strip()}
    assert classes <= {0, 1, 2} and 2 in classes                       # 기포 자동 라벨 존재
    for line in txt.splitlines():
        vals = [float(v) for v in line.split()[1:]]
        assert all(0.0 <= v <= 1.0 for v in vals)
    idx = [_json.loads(l) for l in (tmp_path / "ds/run00/index.jsonl").read_text().splitlines()]
    assert any(r["n_bubbles"] > 0 for r in idx) and (tmp_path / "ds/run00/classes.txt").read_text().startswith("liquid_on_target")
    ymain(["prepare", "--src", str(tmp_path / "ds/run00"), "--out", str(tmp_path / "yolo"), "--split-by", "frame", "--copy"])
    assert (tmp_path / "yolo/data.yaml").exists() and (tmp_path / "yolo/regression.csv").exists()
    assert len(list((tmp_path / "yolo/images/train").glob("*.png"))) + len(list((tmp_path / "yolo/images/val").glob("*.png"))) == len(labels)
    assert (tmp_path / "yolo_cls/train/liquid_off_target").exists()
    ymain(["regress", "--csv", str(tmp_path / "yolo/regression.csv"), "--out", str(tmp_path / "w.npy")])
    assert (tmp_path / "w.npy").exists()


# ---------------- 레시피 실행기
from cmysim.recipe import validate as rvalidate, expand_matrix, RecipeExecutor, load_recipe, EXAMPLE
import yaml as _yaml


def test_recipe_validate_and_expand():
    r = _yaml.safe_load(EXAMPLE)
    assert rvalidate(r) == []
    bad = {"steps": [{"step": "dose", "pump": "P-9"}, {"step": "fly"}, {"foo": 1}]}
    errs = rvalidate(bad)
    assert len(errs) >= 3 and any("P-9" in e for e in errs) and any("fly" in e for e in errs)
    r["matrix"] = {"reactor.rpm": [150, 300], "steps[2].minutes": [1, 2]}
    runs = expand_matrix(r)
    assert len(runs) == 4 and runs[3]["reactor"]["rpm"] == 300 and runs[3]["steps"][2]["minutes"] == 2
    assert "matrix" not in runs[0] and runs[0]["name"].startswith("target_match_closed__")


def test_recipe_explicit_dose_and_measure():
    r = {"name": "t", "reactor": {"heel_mL": 2000, "rpm": 300}, "stocks": {"C": 800},
         "steps": [{"step": "stir", "rpm": 400},
                   {"step": "dose", "pumps": ["P-101", "P-103"], "ratio": [1, 3], "total_mL": 40, "minutes": 1},
                   {"step": "settle", "seconds": 15},
                   {"step": "measure", "label": "a"},
                   {"step": "dose", "pump": "P-102", "strokes": 50, "mA": 12.0},
                   {"step": "hold", "seconds": 20, "label": "b"},
                   {"step": "stop"}]}
    cfg = SystemConfig(seed=7)
    ex = RecipeExecutor(cfg, r)
    assert cfg.tanks[0].conc_mg_L == 800 and cfg.reactor.rpm == 300
    res = run_once(cfg, ex.r, 400.0, controller=ex)
    d = res["dosed_mL"]
    assert abs(d["P-101"] - 10) < 0.6 and abs(d["P-103"] - 30) < 1.0 and abs(d["P-102"] - 50 * 0.19) < 0.4
    assert [m["label"] for m in ex.measurements] == ["a", "b"] and ex.done and res["io_mode"] == "SAFE"
    assert abs(res["c_true"][0] - 10 * 800 / 2049.5) < 0.3                   # 800 mg/L 스톡 반영
    kinds = [k for _, k, _ in ex.log]
    assert kinds.count("step") == 7 and "done" in kinds


def test_recipe_fault_step_and_target(tmp_path):
    p = tmp_path / "f.yaml"
    p.write_text(_yaml.safe_dump({"name": "f", "target": {"hex": "#5A8F7B"},
                                  "steps": [{"step": "inject_fault", "kind": "tank_empty", "arg": "P-101"},
                                            {"step": "dose_to_target", "minutes": 0.5, "on_abort": "stop"},
                                            {"step": "measure", "label": "x"}, {"step": "stop"}]}))
    cfg = SystemConfig(seed=8)
    ex = RecipeExecutor(cfg, load_recipe(p))
    res = run_once(cfg, ex.r, 300.0, controller=ex)
    assert any(k == "fault" for _, k, _ in ex.log) and ex.aborted.startswith("DOSE") and res["tank_mL"][0] <= 100.01
    assert ex.done and not ex.measurements                                # on_abort: stop → measure 생략


# ---------------- 이상탐지
from cmysim import anomaly as AD


def _ad_dataset(tmp_path, n_normal=4, n_fault=2):
    from cmysim.experiment import save_timeseries_csv
    import json as _json
    for i in range(n_normal + n_fault):
        fault = i >= n_normal
        cfg = SystemConfig(seed=20 + i); rec, _ = make_recipe(cfg, target_cmy=[20 + i, 8, 15], dose_minutes=1.0)
        faults = ["tank_empty:P-101@30"] if fault else []
        res = run_once(cfg, rec, 150.0, faults=faults, run_id=f"r{i}")
        d = tmp_path / "ds" / ("fault" if fault else "normal") / f"r{i}"; d.mkdir(parents=True)
        save_timeseries_csv(res, d / "timeseries.csv")
        (d / "meta.json").write_text(_json.dumps(dict(fault_kind="tank_empty" if fault else "", fault_arg="P-101", t_fault=30.0 if fault else None)))
    return tmp_path / "ds"


def test_anomaly_features_offline_equals_online():
    rows = [dict(t=0.5 * i, mA_101=12.0, mA_102=0.0, mA_103=8.0, spm_101=100.0, spm_102=0.0, spm_103=47.0, p_bar=0.8,
                 ph=7.0, temp_C=25.0, rpm=300.0, cC_hat=0.1 * i, cM_hat=0.0, cY_hat=0.05 * i, dE=30 - i) for i in range(30)]
    fb = AD.FeatureBuilder(); feats = fb.available_features(rows)
    assert {"ph", "temp_C", "rpm"} <= set(feats) and "flow_101" not in feats       # 로드셀 열이 없으면 유량 특징 제외
    X = fb.matrix(rows, feats)
    fb.reset(); Y = np.array([[f[k] for k in feats] for f in (fb.push(r) for r in rows)])
    assert np.allclose(X, Y)
    j = feats.index("r_spm_101"); assert abs(X[-1, j] - (200 * (12 - 4.4) / 15.2 - 100)) < 1e-9
    assert X[-1, feats.index("d_dE")] == -2.0                                   # (−1)/0.5


def test_anomaly_pca_train_eval_online(tmp_path):
    ds = _ad_dataset(tmp_path)
    AD.main(["train", "--data", str(ds), "--model", "pca", "--out", str(tmp_path / "m"), "--val", "0.25", "--window", "10"])
    det = AD.Detector.load(tmp_path / "m")
    summary, res = AD.evaluate(det, ds, verbose=False)
    assert summary["n_fault"] == 2 and summary["detected"] == 2 and summary["median_delay_s"] < 15
    assert summary["false_alarm_rate"] < 0.05
    # 온라인 push 와 오프라인 score_rows 가 같은 점수
    rows = AD.resample(AD.canonical_rows(ds / "fault" / "r4" / "timeseries.csv"), 0.5)
    s, _, t = det.score_rows(rows)
    det.reset(); online = [o["score"] for o in (det.push(r) for r in rows) if o]
    assert np.allclose(s, online, rtol=1e-6)
    assert AD.fusion_score(dE=4.0, ae_ratio=2.0)[0] == 1.0 * 2.0 + 1.5 * 2.0


def test_anomaly_conv_numpy_matches_torch():
    try:
        import torch  # noqa: F401
    except ImportError:
        import pytest; pytest.skip("torch 없음")
    rng = np.random.default_rng(0)
    Xw = rng.normal(size=(64, 10, 6))
    m = AD.ConvAutoencoder(10, 6, latent=4, hidden=8).fit(Xw, epochs=2)
    s_t, _ = m.score(Xw[:5])
    m2 = AD.ConvAutoencoder(10, 6, latent=4, hidden=8); m2.np_weights = m.np_weights
    s_n, _ = m2.score(Xw[:5])
    assert np.allclose(s_t, s_n, rtol=1e-4, atol=1e-5)


# ---------------- 로드셀 유량
from cmysim.loadcell import LoadCellConfig, FlowEstimator, FlowCheck, SimLoadCell
from cmysim.process import StockTank


def test_flow_estimator_slope_and_disturbance():
    lc = LoadCellConfig(backend="sim"); est = FlowEstimator(lc, 0); chk = FlowCheck()
    rng = np.random.default_rng(1)
    t, g = 0.0, 2000.0
    for i in range(400):                               # 40 s @ 10 Hz, 20 mL/min = 0.3333 g/s
        t = i * 0.1; g = 2000.0 - 20 / 60 * t
        st = est.push(t, g + rng.normal(0, 0.05))
    assert st["valid"] and abs(st["flow_mL_min"] - 20.0) < 0.6 and abs(st["delivered_mL"] - 13.3) < 0.4
    assert chk.check(t, "P-101", 20.0, st)[0] == "OK"
    st = est.push(t + 0.1, g + 15.0)                   # 병을 건드림 → 무효
    assert not st["valid"] and est.n_disturb == 1 and chk.check(t + 0.1, "P-101", 20.0, st)[0] == "DISTURBED"
    # 공기 유입: 질량은 절반 속도로만 줄어듦 → 6 s 유지 후 FLOW_LOW
    est2 = FlowEstimator(lc, 0); chk2 = FlowCheck(); status = "OK"
    for i in range(400):
        tt = i * 0.1; st2 = est2.push(tt, 2000.0 - 10 / 60 * tt + rng.normal(0, 0.05))
        status, ratio = chk2.check(tt, "P-101", 20.0, st2)
    assert status == "FLOW_LOW" and abs(ratio - 0.5) < 0.1
    assert chk2.check(0, "P-102", 20.0, dict(mass_g=50.0, low=True, valid=True, flow_mL_min=0))[0] == "TANK_LOW"


def test_ionode_loadcell_telemetry_and_volume_mismatch():
    cfg = SystemConfig(seed=11); rec, _ = make_recipe(cfg, target_cmy=[20, 8, 15], dose_minutes=1.0)
    res = run_once(cfg, rec, 200.0, faults=["pump_air:P-101@20"])
    h = res["hist"]
    assert h["flow"].shape[1] == 3 and np.nanmax(h["mass"][:, 0]) > 1900           # 로드셀 질량 기록
    valid = ~np.isnan(h["flow"][:, 1])
    assert abs(np.nanmedian(h["flow"][valid & (h["cmd_mA"][:, 1] > 5), 1]) - np.nanmedian(
        h["fb_spm"][valid & (h["cmd_mA"][:, 1] > 5), 1]) * 0.19) < 1.0                 # 정상 펌프: 로드셀 ≈ 스트로크 유량
    al = " ".join(a[1] for a in res["alarms"])
    assert "FLOW_LOW P-101" in al and "VOLUME_MISMATCH P-101" in al
    assert "FLOW_LOW P-102" not in al and "FLOW_LOW P-103" not in al
    # 이상탐지 특징에 로드셀 유량이 들어가는지
    from cmysim.experiment import save_timeseries_csv
    import tempfile, os
    with tempfile.TemporaryDirectory() as d:
        save_timeseries_csv(res, os.path.join(d, "ts.csv"))
        rows = AD.resample(AD.canonical_rows(os.path.join(d, "ts.csv")), 0.5)
    fb = AD.FeatureBuilder(); feats = fb.available_features(rows)
    assert "flow_101" in feats and "r_flow_101" in feats
    X = fb.matrix(rows, feats); j = feats.index("r_flow_101")
    t = np.array([r["t"] for r in rows])
    assert np.nanmean(X[(t > 40) & (t < 55), j]) > 5.0                               # 공기 유입 후 기대−실측 양수


# ---------------- pH 제어
from cmysim.ph_control import PHModel, PHProbe, PHController, PHGains, BufferSpecies, simulate, flow_to_mA


def test_ph_model_basic():
    m = PHModel(2.0, 7.0)
    assert abs(m.pH() - 7.0) < 1e-3
    p0 = m.pH(); m.add_base(10.0, 0.1); assert m.pH() > p0 + 0.2          # 염기 → pH 상승
    m.add_acid(0.002); assert m.pH() < 7.5                                 # 같은 몰의 산 → 되돌아옴
    m2 = PHModel(2.0, 5.0, [BufferSpecies(0.01, 4.8)])
    assert abs(m2.pH() - 5.0) < 1e-3 and m2.buffer_capacity() > 0.003      # 구연산 완충: β 수 mmol/L/pH
    pr = PHProbe(8.0, noise=0.0); pr.step(7.0, 0.0); ys = [pr.step(10.0, 1.0) for _ in range(8)]
    assert 8.7 < ys[-1] < 9.1                                              # 7 → 10 스텝, 1τ(8 s) 에서 63 %


def test_ph_controller_reaches_setpoint_without_overshoot():
    hist, ctl, model = simulate(10.5, 7.0, 2.0, 0.1, duration=600, seed=1)
    m = ctl.metrics()
    assert abs(hist["ph_meas"][-1] - 10.5) < 0.2 and m["overshoot"] < 0.3 and not ctl.fault
    assert np.where(np.abs(hist["ph_meas"] - 10.5) < 0.2)[0][0] * 0.5 < 400                     # 400 s 안에 ±0.2 도달
    # 산 부하가 들어와도 유지
    hist2, ctl2, _ = simulate(10.5, 7.0, 2.0, 0.1, load_mol_min=0.0002, load_start_s=200, duration=900, seed=2)
    assert abs(hist2["ph_meas"][-1] - 10.5) < 0.2 and hist2["flow"][-20:].mean() > 1.0   # 부하 보상 유량 (0.2 mmol/min ÷ 0.1 M = 2 mL/min)
    assert flow_to_mA(0) == 0.0 and abs(flow_to_mA(38.0) - 19.6) < 1e-9 and 4.4 < flow_to_mA(1.0) < 5.0


def test_ph_safety_limits():
    g = PHGains(cap_enabled=False, Kp=50.0)
    ctl = PHController(10.0, g, naoh_mol_L=0.1)
    ctl.update(0.0, 7.0); assert ctl.out == g.out_max
    ctl.update(1.0, 12.5); assert ctl.fault.startswith("PH_LIMIT") and ctl.out == 0.0
    ctl2 = PHController(10.0, g, naoh_mol_L=0.1)
    for i in range(200):                                                   # 100 s 동안 최대 투입인데 pH 가 안 움직임
        ctl2.update(i * 0.5, 7.0)
    assert ctl2.fault.startswith("STUCK")


def test_recipe_ph_control_step():
    r = {"name": "ph", "reactor": {"heel_mL": 2000, "rpm": 300},
         "ph": {"initial": 7.0, "naoh_pump": "P-103", "naoh_mol_L": 0.1},
         "steps": [{"step": "stir", "rpm": 300},
                   {"step": "ph_control", "pump": "P-103", "setpoint": 10.0, "seconds": 400, "label": "up"},
                   {"step": "stop"}]}
    cfg = SystemConfig(seed=9)
    ex = RecipeExecutor(cfg, r)
    assert cfg.tanks[2].role == "naoh"
    res = run_once(cfg, ex.r, 600.0, controller=ex)
    h = res["hist"]
    assert abs(h["ph"][-1] - 10.0) < 0.2 and h["naoh_mL"][-1] > 1.0 and res["dosed_mL"]["P-103"] > 1.0
    assert ex.measurements and ex.measurements[-1]["label"] == "up" and abs(ex.measurements[-1]["final_err"]) < 0.2
    assert res["c_true"][2] < 1e-6                                          # NaOH 펌프는 염료를 넣지 않음
    assert not any("INTERLOCK" in a[1] for a in res["alarms"])


# ---------------- 양방향 pH 제어 + 펄스 펌프
from cmysim.config import PULSE_PUMP_IDS


def test_bidirectional_ph_step_down_and_relay():
    hist, ctl, _ = simulate(10.5, 7.0, 2.0, 0.1, duration=900, seed=3, acid_mol_L=0.1, sp_steps=((400, 8.0),))
    m = ctl.metrics()
    assert abs(hist["ph_meas"][-1] - 8.0) < 0.2 and m["acid_mL"] > 1.0 and m["overshoot"] < 0.3 and not ctl.fault
    sgn = np.sign(hist["flow"]); nz = np.where(sgn != 0)[0]
    switches = [hist["t"][nz[i]] for i in range(1, len(nz)) if sgn[nz[i]] != sgn[nz[i - 1]]]
    assert all(b - a >= 10.0 - 1e-9 for a, b in zip(switches, switches[1:]))                   # 방향 전환 간격 ≥ min_switch_s
    _, ctl2, _ = simulate(10.0, 9.5, 2.0, 0.1, duration=900, mode="relay", acid_mol_L=0.1, relay_d=2.0)
    r = ctl2.relay_result()
    assert r and r["Ku"] > 0 and 20 < r["Tu"] < 300                                           # 부하 없이도 대칭 릴레이 진동


def test_ionode_pulse_pump_dosing_and_interlock():
    cfg = SystemConfig(seed=4); plant = SimPlant(cfg); bus = Bus(); io = IONode(cfg, SimHAL(plant), bus)
    bus.send_cmd(dict(cmd="arm")); bus.send_cmd(dict(cmd="run_enable", on=True))
    bus.send_cmd(dict(cmd="pulse_rate", id="P-104", spm=120)); io.tick(0.1)
    assert io.pulse_spm["P-104"] == 0.0 and any("INTERLOCK P-104" in a[1] for a in io.alarms)   # 밸브 닫힘
    bus.send_cmd(dict(cmd="valve", id="XV-104", open=True)); bus.send_cmd(dict(cmd="pulse_dose", id="P-104", strokes=20, spm=120))
    t = 0.1
    for _ in range(300):
        t += 0.1; bus.send_cmd(dict(cmd="heartbeat")); io.tick(t); plant.step(0.1)
        if io.pulse_target["P-104"] is None and io.pulse_strokes["P-104"] >= 20:
            break
    assert io.pulse_strokes["P-104"] == 20 and plant.pulse_pumps["P-104"].strokes_total == 20
    assert abs(plant.reactor.acid_mL - 20 * 0.19) < 0.2 and plant.reactor.ph_true < 6.9          # 산 0.1 M 3.8 mL → pH 하강
    tele = bus.latest(); assert tele["pulse_pumps"]["P-104"]["strokes"] == 20 and not tele["pulse_pumps"]["P-104"]["dosing"]
    assert 9.5 < t < 11.5                                                                       # 120 spm → 20 스트로크 ≈ 10 s


def test_daqhats_pulse_output_mapping():
    hal = _hal()
    fdh.LOG.clear(); hal.io.pulse_ms = 0.0
    assert hal.pulse("P-104") and fdh.LOG[:2] == [(1, "dio", 6, 1), (1, "dio", 6, 0)]
    hal.valve("XV-104", True); assert hal.b["mcc152#2"].pin_level(7) == 1
    hal.close(); assert hal.b["mcc152#2"].pin_level(7) == 0


def test_recipe_bidirectional_ph_with_pulse_acid_pump():
    r = load_recipe("recipes/tierB_ph_bidirectional.yaml")
    r["steps"] = r["steps"][:3] + [{"step": "stop"}]                                           # 동조 스텝 제외 (시간)
    cfg = SystemConfig(seed=12); ex = RecipeExecutor(cfg, r)
    assert cfg.tanks[3].role == "acid" and cfg.tanks[2].role == "naoh"
    res = run_once(cfg, ex.r, 800.0, controller=ex)
    labels = {m["label"]: m for m in ex.measurements}
    assert abs(labels["up"]["final_err"]) < 0.25 and abs(labels["down"]["final_err"]) < 0.25
    assert res["pulse_dosed_mL"]["P-104"] > 1.0 and res["acid_mL"] > 1.0 and labels["down"]["acid_mL"] > 1.0
    assert not any("INTERLOCK" in a[1] or "PULSE_IGNORED" in a[1] for a in res["alarms"])


# ---------------- 통합 시험 (Tier C 공침)
from cmysim import integration_test as IT


def test_integration_tierC_inprocess_and_fault(tmp_path):
    checks, res, ex = IT.scenario_A(tmp_path / "it", duration=2400.0)
    failed = [c for c in checks if not c[1]]
    assert not failed, failed
    assert res["turbidity_ntu"] > 50 and res["feed_mL"]["cacl2"] > 50 and res["feed_mL"]["na2co3"] > 50
    checks_c, res_c, ex_c = IT.scenario_C(tmp_path / "it", duration=1200.0)
    failed = [c for c in checks_c if not c[1]]
    assert not failed, failed
    assert IT.write_report(tmp_path / "it", {"A": checks, "C": checks_c}) and (tmp_path / "it" / "report.md").exists()


def test_precip_model_basics():
    from cmysim.ph_control import PHModel
    from cmysim.precip import PrecipModel
    ph = PHModel(0.5, 7.0); pm = PrecipModel(ph)
    pm.add_cacl2(10.0, 0.2); p1 = ph.pH()
    pm.add_na2co3(10.0, 0.2); p2 = ph.pH()
    assert p2 > p1 + 1.0                                      # Na2CO3 는 염기성
    for _ in range(600):
        st = pm.step(0.1, ph.pH())
    assert st["solid_g_L"] > 0 and st["turbidity_ntu"] > 0 and pm.S >= 1.0 and ph.pH() < p2   # 침전 → 탁도, pH 하강


# ---------------- 펄스(접점) 모드로 P-101~103 구동
def test_pulse_mode_all_pumps_closed_loop_and_translation():
    from cmysim.config import rig_prominent_feeder, pump_control_mode
    cfg = rig_prominent_feeder("pulse"); cfg.seed = 3
    assert pump_control_mode(cfg, "P-101") == "pulse" and pump_control_mode(cfg, "P-104") == "pulse"
    plant = SimPlant(cfg); bus = Bus(); io = IONode(cfg, SimHAL(plant), bus)
    assert set(io.pulse_ids) == {"P-101", "P-102", "P-103", "P-104"}
    bus.send_cmd(dict(cmd="arm")); bus.send_cmd(dict(cmd="run_enable", on=True))
    bus.send_cmd(dict(cmd="valve", id="XV-101", open=True)); bus.send_cmd(dict(cmd="dose", id="P-101", mA=12.0, strokes=30))
    t = 0.0
    for _ in range(400):
        t += 0.1; bus.send_cmd(dict(cmd="heartbeat")); io.tick(t); plant.step(0.1)
        if io.pulse_target["P-101"] is None and io.strokes["P-101"] >= 30:
            break
    tele = bus.latest()
    assert tele["pumps"]["P-101"]["mode"] == "pulse" and tele["pumps"]["P-101"]["strokes"] == 30 and not tele["pumps"]["P-101"]["dosing"]
    assert plant.pulse_pumps["P-101"].strokes_total == 30 and abs(plant.reactor.V_mL - 2000 - 30 * 0.19) < 0.2
    assert 17 < t < 20                                                        # 12 mA ≙ 100 spm → 30 스트로크 ≈ 18 s
    assert not any("NO_STROKE" in a[1] or "INTERLOCK" in a[1] for a in io.alarms)
    rec, _ = make_recipe(cfg, "#5A8F7B", dose_minutes=1.0)
    res = run_once(cfg, rec, 300.0)
    assert res["pump_mode"] == "pulse" and res["matched"] and res["strokes"]["P-101"] > 300


def test_daqhats_pulse_mode_pins():
    io = IOConfig(ai_average=1, pump_mode="pulse")
    fdh.LOG.clear(); hal = DaqHatsHAL(io, daqhats_module=fdh)
    b1, b2 = hal.b["mcc152#1"], hal.b["mcc152#2"]
    assert b1.direction[6] == 0 and b1.direction[7] == 0 and b2.direction[0] == 0          # 펄스 핀 출력
    assert b1.direction[1] == 1 and b1.direction[0] == 1                                 # OD/EF 는 건드리지 않음 (입력 그대로)
    hal.io.pulse_ms = 0.0; fdh.LOG.clear()
    assert hal.pulse("P-103") and fdh.LOG[:2] == [(1, "dio", 0, 1), (1, "dio", 0, 0)]


def test_daqhats_low_trigger_relay_polarity():
    """로우 트리거 릴레이 모듈: 쉼 상태 High(릴레이 OFF), 펄스는 Low 로 떨어졌다 돌아온다. 부팅 직후 접점이 닫히면 안 된다."""
    io = IOConfig(ai_average=1, pump_mode="pulse", pulse_active_high=False, valve_active_high=False, run_enable_active_high=False)
    fdh.LOG.clear(); hal = DaqHatsHAL(io, daqhats_module=fdh)
    b1, b2 = hal.b["mcc152#1"], hal.b["mcc152#2"]
    assert b1.pin_level(6) == 1 and b1.pin_level(7) == 1 and b2.pin_level(0) == 1      # 펄스 핀 쉼 = High = 릴레이 OFF
    assert b1.pin_level(4) == 1 and b2.pin_level(5) == 1                                # 밸브·운전허가도 OFF
    hal.io.pulse_ms = 0.0; fdh.LOG.clear()
    assert hal.pulse("P-101") and fdh.LOG[:2] == [(0, "dio", 6, 0), (0, "dio", 6, 1)]
    hal.valve("XV-101", True); assert b1.pin_level(4) == 0                             # 열림 = Low


# ---------------- 브라우저 UI 세션 엔진 (서버 없이)
def test_ui_session_engine_runs_and_serializes():
    import json as _json
    from cmysim.ui import SimSession
    s = SimSession(); s.reset(dict(target="#5A8F7B", dose_min=1.0, seed=2))
    for _ in range(3000):                                               # 300 s: 펄스 200 spm 상한이면 도징 ≈110 s + 정착
        s.step()
    st = s.state(0); _json.dumps(st)
    assert st["ctl_state"] == "DONE" and st["dE"] < 1.5 and st["n"] > 100 and st["io"]["pumps"]["P-101"]["strokes"] > 300
    assert st["hist"]["t"][-1] <= st["t"] and len(st["hist"]["c_true"]) == len(st["hist"]["t"])
    s.inject("tank_empty", "P-101")
    assert any("FAULT_INJECTED" in e[2] for e in s.state(0)["events"])
    m = SimSession(); m.reset(dict(manual=True))
    m.manual(dict(cmd="dose", id="P-101", mA=12, strokes=10))        # 밸브 닫힘 → 인터록 거부
    for _ in range(20): m.step()
    assert any("INTERLOCK" in e[2] for e in m.state(0)["events"])
    m.manual(dict(cmd="valve", id="XV-101", open=True)); m.manual(dict(cmd="dose", id="P-101", mA=12, strokes=10))
    for _ in range(200): m.step()
    assert m.state(0)["io"]["pumps"]["P-101"]["strokes"] == 10


# ---------------- 운전 중 실시간 오버라이드 (속도 배율·보류)
def test_ionode_live_rate_scale_and_hold():
    from cmysim.config import rig_prominent_feeder
    cfg = rig_prominent_feeder("pulse"); plant = SimPlant(cfg); bus = Bus(); io = IONode(cfg, SimHAL(plant), bus)
    bus.send_cmd(dict(cmd="arm")); bus.send_cmd(dict(cmd="run_enable", on=True)); bus.send_cmd(dict(cmd="valve", id="XV-101", open=True))
    bus.send_cmd(dict(cmd="dose", id="P-101", mA=19.6, strokes=1000)); io.tick(0.1)
    assert abs(io.pulse_spm["P-101"] - 200) < 1e-6
    bus.send_cmd(dict(cmd="rate_scale", id="P-101", factor=0.5)); io.tick(0.2)
    assert abs(io.pulse_spm["P-101"] - 100) < 1e-6 and io.pulse_target["P-101"] == 1000          # 목표 유지, 속도 절반
    bus.send_cmd(dict(cmd="hold", id="P-101", on=True)); io.tick(0.3)
    n0 = io.strokes["P-101"]; t = 0.3
    for _ in range(30): t += 0.1; bus.send_cmd(dict(cmd="heartbeat")); io.tick(t); plant.step(0.1)
    assert io.strokes["P-101"] == n0 and bus.latest()["pumps"]["P-101"]["hold"] is True
    bus.send_cmd(dict(cmd="hold", id="P-101", on=False)); bus.send_cmd(dict(cmd="rate_scale", id="P-101", factor=1.0))
    for _ in range(30): t += 0.1; bus.send_cmd(dict(cmd="heartbeat")); io.tick(t); plant.step(0.1)
    assert io.strokes["P-101"] > n0 + 5 and bus.latest()["pumps"]["P-101"]["scale"] == 1.0
    cfg2 = SystemConfig(); plant2 = SimPlant(cfg2); bus2 = Bus(); io2 = IONode(cfg2, SimHAL(plant2), bus2)
    bus2.send_cmd(dict(cmd="arm")); bus2.send_cmd(dict(cmd="run_enable", on=True)); bus2.send_cmd(dict(cmd="valve", id="XV-102", open=True))
    bus2.send_cmd(dict(cmd="pump", id="P-102", mA=19.6)); bus2.send_cmd(dict(cmd="rate_scale", id="P-102", factor=0.5)); io2.tick(0.1)
    assert abs(io2.cmd_mA["P-102"] - 12.0) < 1e-6                                              # 100 spm ≙ 12.0 mA


def test_ui_step_mode_and_immediate_target_change():
    from cmysim.ui import SimSession
    s = SimSession(); s.reset(dict(target="#5A8F7B", dose_min=1.0, seed=4))
    assert s.state(0)["stage"]["key"] == "PLAN" and s.t == 0.0 and len(s.plan) == 3          # 준비(0 s): 계획만
    s.step_mode = True
    seen = []
    for _ in range(4000):
        if s.paused:
            seen.append(s.ctl.state); s.paused = False
        s.step()
        if s.ctl.state == "DONE" and s.paused:
            seen.append("DONE"); break
    assert seen[:4] == ["PRIME", "DOSE", "SETTLE", "MEASURE"] and "DONE" in seen            # 단계마다 멈춤
    de0 = s.ctl.de
    s.change_target("#4A6FA5")                                                                # DONE 에서 목표 변경 → 즉시 재측정·트림
    assert s.ctl.state == "MEASURE" and s.state(0)["target_hex"] == "#4A6FA5" and s.ctl.de > de0
    s.paused = False; s.step_mode = False
    for _ in range(3000):
        s.step()
        if s.ctl.done: break
    assert s.ctl.done and s.ctl.trims >= 1
    s2 = SimSession(); s2.reset(dict(target="#5A8F7B")); s2.run_until = "SETTLE"
    for _ in range(3000):
        s2.step()
        if s2.paused: break
    assert s2.paused and s2.ctl.state == "SETTLE" and s2.run_until is None


def test_ui_loads_real_camera_calibration(tmp_path):
    import json as _json
    from cmysim.ui import SimSession
    cal = dict(E=[[0.025, 0.003, 0.0], [0.004, 0.022, 0.002], [0.0, 0.003, 0.030]], I0=[0.88, 0.87, 0.85], gamma=2.2, glare=0.01,
               cond=1.5, samples=[dict(dye="C", conc=5, A=[0.12, 0.02, 0])], note="test rig")
    (tmp_path / "calibration.json").write_text(_json.dumps(cal))
    s = SimSession(); s.reset(dict(target="#5A8F7B"))
    info = s.load_calibration(path=str(tmp_path / "calibration.json"))
    assert info["custom"] and info["samples"] == 1 and abs(info["I0"][2] - 0.85) < 1e-9
    assert np.allclose(s.cfg.camera.E, cal["E"]) and np.allclose(s.ctl.E, cal["E"]) and np.allclose(s.plant.camera.spec.E, cal["E"])
    c_before = s.recipe.c_target.copy()
    for _ in range(2500): s.step()                                        # 실측 E 로도 매칭이 된다
    assert s.ctl.done and s.state(0)["dE"] < 1.5
    s.load_calibration(None)
    assert not s.calib_info()["custom"] and not np.allclose(s.recipe.c_target, c_before)   # 기본 행렬로 되돌리면 c* 가 달라진다


def test_ui_safe_stop_aborts_controller_and_blocks_valves():
    """전체 정지(SAFE): I/O 노드 즉시 SAFE, 제어기 DONE(중단), SAFE 중 밸브 열기 거부, 지금 트림으로 재무장."""
    from cmysim.ui import SimSession
    s = SimSession(); s.reset(dict(s.params))
    for _ in range(int(20 / s.cfg.dt)):
        s.step()
    assert s.ctl.state == "DOSE" and s.io.mode == "RUN"
    s.safe_stop()                                             # 틱 없이도 즉시 반영 (일시정지 중 누른 경우)
    assert s.io.mode == "SAFE" and not s.io.run_en
    assert not any(s.io.valve_on[v] for v in ("XV-101", "XV-102", "XV-103"))
    assert s.ctl.state == "DONE" and "SAFE" in s.ctl.aborted
    c_after = s.plant.reactor.c_true.copy()
    for _ in range(int(60 / s.cfg.dt)):
        s.step()
    assert s.ctl.state == "DONE" and s.io.mode == "SAFE"      # 제어기가 SETTLE/TRIM 으로 이어가지 않는다
    assert max(abs(s.plant.reactor.c_true - c_after)) < 1e-6 # 더 이상 투입 없음
    s.manual(dict(cmd="valve", id="XV-101", open=True)); s.step()
    assert not s.io.valve_on["XV-101"] and any("REJECT valve" in a[1] for a in s.io.alarms)
    s.trim_now()                                              # 재무장 → MEASURE 부터 다시
    for _ in range(int(1 / s.cfg.dt)):
        s.step()
    assert s.io.mode == "RUN" and s.ctl.state == "MEASURE" and s.ctl.aborted == ""


def test_controller_aborts_when_io_goes_safe():
    """I/O 노드가 운전 중 스스로 SAFE 가 되면(워치독 등) 제어기는 투입을 멈추고 DONE 으로 중단한다."""
    from cmysim.ui import SimSession
    s = SimSession(); s.reset(dict(s.params))
    for _ in range(int(20 / s.cfg.dt)):
        s.step()
    s.io.safe("test")
    for _ in range(int(3 / s.cfg.dt)):
        s.step()
    assert s.ctl.state == "DONE" and "SAFE" in s.ctl.aborted


def test_gamut_sign_check_matches_pdf_example():
    """PDF '목표색 #53F3B6 이 추출 안 되는 이유': M 이 음수 → 색역 밖, 최근접 #55C5BB, c*=35.9/0/10.6, ΔE≈16.6. 대각 E 면 색역 안."""
    from cmysim import gamut
    cfg = rig_prominent_feeder()
    r = gamut.check_target(cfg, "#53F3B6")
    assert not r["in_gamut"] and r["negative"] == ["M"] and r["nearest"] == "#55C5BB"
    assert abs(r["c"][0] - 35.9) < 0.2 and r["c"][1] == 0.0 and abs(r["c"][2] - 10.6) < 0.2 and abs(r["resid_dE"] - 16.56) < 0.1
    assert gamut.check_target(cfg, "#5A8F7B")["in_gamut"]
    cfg.camera.E = gamut.ideal_matrix(cfg.camera.E)                        # 이상적 CMY: 흰색보다 어두운 모든 색이 색역 안
    r2 = gamut.check_target(cfg, "#53F3B6")
    assert r2["in_gamut"] and r2["resid_dE"] < 0.5
    m = gamut.analyze_matrix(cfg.camera.E)
    assert m["worst_cross"] == 0.0 and m["grade"] == "좋음"


def test_gamut_brighter_than_water_and_cloud():
    from cmysim import gamut
    cfg = rig_prominent_feeder()
    cam = cfg.camera
    water = optics.rgb8_to_hex(optics.conc_to_rgb8(cam.E, cam.I0, np.zeros(3), cam.gamma, cam.glare))
    assert gamut.check_target(cfg, water)["in_gamut"]                      # 물 자체 (I0 = 0.9 → 흰색보다 약간 어두움)
    r = gamut.check_target(cfg, "#FFFFFF")
    assert not r["in_gamut"] and len(r["brighter_than_water"]) == 3        # 흰색은 물보다 밝아 불가
    cloud = gamut.gamut_cloud(cfg, n=5)
    assert len(cloud["points"]) == 125 and cloud["ab_area"] > 1000
    # 이상적 CMY 의 색역이 실제(교차 흡수) 보다 넓다
    cfg2 = rig_prominent_feeder(); cfg2.camera.E = gamut.ideal_matrix(cfg2.camera.E)
    assert gamut.gamut_cloud(cfg2, n=5)["ab_area"] > cloud["ab_area"]


def test_ui_gamut_api_and_ideal_toggle():
    from cmysim.ui import SimSession
    s = SimSession(); s.reset(dict(s.params))
    g = s.gamut_info("#53F3B6")
    assert not g["check"]["in_gamut"] and len(g["cloud"]) == 729 and g["matrix"]["cond"] > 1
    s.load_calibration(ideal=True)
    assert s.calib_name.startswith("이상적") and s.gamut_info("#53F3B6")["check"]["in_gamut"]
    s.load_calibration(None)
    assert s.calib is None


class _FakeI2C:
    def __init__(self): self.log = []
    def write_byte_data(self, addr, reg, val): self.log.append((addr, reg, val))


def test_mcp23017_relay_mapping_and_hal_valves():
    """릴레이 제어보드(Relay_module_v1) 넷리스트 기준: S1~8 = U1 GPB, S9~16 = U1 GPA, S17~24 = U2 GPB, S25~32 = U2 GPA.
    HAL: 밸브가 relays 에 있으면 I2C 로, RUN_ENABLE 은 DIO 여러 핀에 동시에."""
    from cmysim.daqhats_hal import MCP23017Relays
    assert MCP23017Relays.locate(1) == ("U1", "B", 0) and MCP23017Relays.locate(8) == ("U1", "B", 7)
    assert MCP23017Relays.locate(9) == ("U1", "A", 0) and MCP23017Relays.locate(17) == ("U2", "B", 0) and MCP23017Relays.locate(32) == ("U2", "A", 7)
    bus = _FakeI2C()
    io = IOConfig(ai_average=1, pump_mode="pulse",
                  dio={"P-101": ["mcc152#1", 4], "P-102": ["mcc152#1", 5], "P-103": ["mcc152#1", 6], "RUN_ENABLE": [["mcc152#1", 7], ["mcc152#2", 4], ["mcc152#2", 5]]},
                  mcp23017={"bus": 1, "addr_u1": 32, "addr_u2": 33, "relays": {"XV-101": 1, "XV-102": 2, "XV-103": 3}})
    fdh.LOG.clear(); hal = DaqHatsHAL(io, daqhats_module=fdh, i2c_bus=bus)
    # 초기화: U1 포트 B 의 비트 0~2 만 출력(IODIRB = 0xF8), OLATB 0 먼저
    assert (32, 0x15, 0x00) in bus.log and (32, 0x01, 0xF8) in bus.log and (33, 0x01, 0xFF) in bus.log
    bus.log.clear(); assert hal.valve("XV-102", True) and bus.log == [(32, 0x15, 0b010)]
    hal.valve("XV-101", True); assert bus.log[-1] == (32, 0x15, 0b011)
    hal.valve("XV-102", False); assert bus.log[-1] == (32, 0x15, 0b001)
    assert hal.valve("XV-104", True) is False                      # 어디에도 없는 밸브는 무시
    b1, b2 = hal.b["mcc152#1"], hal.b["mcc152#2"]
    hal.run_enable(True); assert b1.pin_level(7) == 1 and b2.pin_level(4) == 1 and b2.pin_level(5) == 1
    hal.io.pulse_ms = 0.0; fdh.LOG.clear(); assert hal.pulse("P-103") and fdh.LOG[:2] == [(0, "dio", 6, 1), (0, "dio", 6, 0)]   # 기본 주소: mcc152#1 = 0
    hal.close(); assert bus.log[-1][2] == 0 and b1.pin_level(7) == 0   # 릴레이 전부 OFF, Pause 열림


def test_relay_ctl_sim_and_hybrid_hal():
    """relay_ctl: 토큰 해석, ON/OFF 가 칩 래치에 반영, 되읽기 정상. RelayHybridHAL: 밸브 명령이 릴레이로."""
    from cmysim import relay_ctl
    bus = relay_ctl.SimBus(present=(0x20, 0x24))
    assert relay_ctl.scan(bus) == [0x20, 0x24]
    ctl = relay_ctl.RelayCtl(bus, 0x20, 0x24, {"XV-101": 1, "XV-102": 2, "XV-103": 3}, sim=True)
    assert ctl.resolve("XV-102") == [2] and ctl.resolve("1-3") == [1, 2, 3] and ctl.resolve("inst") == [1, 2, 3] and len(ctl.resolve("all")) == 32
    ctl.set(1, True); ctl.set(17, True)
    assert bus.reg[0x20][relay_ctl.OLATB] & 1 and bus.reg[0x24][relay_ctl.OLATB] & 1 and ctl.readback() == []
    bus.reg[0x20][relay_ctl.OLATB] = 0                       # 통신 오류 흉내 → 되읽기가 잡아냄
    assert any("릴레이 1" in s for s in ctl.readback())
    ctl.all_off(); assert not any(ctl.state.values())
    assert relay_ctl.main(["--sim", "hold", "XV-101", "0"]) == 0
    # 하이브리드 HAL
    from cmysim.daqhats_hal import MCP23017Relays
    from cmysim.nodes import RelayHybridHAL, SimPlant
    from cmysim.config import rig_prominent_feeder
    b2 = relay_ctl.SimBus(present=(0x20, 0x24)); mcp = MCP23017Relays({"addr_u1": 0x20, "addr_u2": 0x24, "relays": {"XV-101": 1, "XV-102": 2, "XV-103": 3}, "rst_gpio": None}, bus=b2)
    hal = RelayHybridHAL(SimPlant(rig_prominent_feeder()), mcp, {"XV-101": 1, "XV-102": 2, "XV-103": 3})
    hal.valve("XV-102", True); assert b2.reg[0x20][relay_ctl.OLATB] == 0b010 and hal.p.valves["XV-102"].coil
    hal.valve("XV-102", False); assert b2.reg[0x20][relay_ctl.OLATB] == 0
    assert hal.read_ph() > 0                                   # 나머지는 시뮬레이션으로 위임


def test_io_ctl_console_drives_io_node():
    """운전 콘솔: in-process Bus 로 I/O 노드를 직접 다룬다 — arm → enable → valve → dose → wait → safe."""
    from cmysim.io_ctl import Console, fmt_status
    from cmysim.nodes import Bus, IONode, SimPlant, SimHAL
    from cmysim.config import rig_prominent_feeder
    cfg = rig_prominent_feeder("pulse"); cfg.dac.calibrated = True
    plant = SimPlant(cfg); bus = Bus(); node = IONode(cfg, SimHAL(plant), bus)
    clock = {"t": 0.0}
    def tick():
        for _ in range(5):
            clock["t"] += cfg.dt; node.tick(clock["t"]); plant.step(cfg.dt)
    con = Console(bus, heartbeat=False, tick=tick, out=lambda *a: None)
    out = []
    con.out = lambda s: out.append(str(s))
    assert con.do("status") and "mode=SAFE" in out[-1]
    assert con.do("prime P-101 20 150")
    t = con.tele(); assert t["mode"] == "RUN" and t["run_enable"] and t["valves"]["XV-101"] and t["pumps"]["P-101"]["dosing"]
    for _ in range(200):
        if not con.tele()["pumps"]["P-101"]["dosing"]: break
        tick()
    assert not con.tele()["pumps"]["P-101"]["dosing"] and abs(con.tele()["pumps"]["P-101"]["strokes"] - 20) <= 1
    assert con.do("valve XV-101 close") and not con.tele()["valves"]["XV-101"]
    assert con.do("safe") and con.tele()["mode"] == "SAFE"
    assert con.do("valve XV-101 open") and not con.tele()["valves"]["XV-101"]       # SAFE 에서는 거부
    assert con.do("q") is False
    assert "P-101" in fmt_status(con.tele())
