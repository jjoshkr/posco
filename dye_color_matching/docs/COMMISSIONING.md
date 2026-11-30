# 시운전 순서 — 릴레이 → MCC 보드 → 운전 콘솔 → 폐루프

전제: Pi(`powerxlab`, 사용자 `powerx`)에 SSH 가 되고, `~/dye_color_matching` 에 코드가 있고, `pip install --break-system-packages smbus2 pyzmq numpy` 가 끝난 상태.
모든 단계에서 220 V 와 24 V 는 **마지막까지 연결하지 않는다.**

## 1단계. 릴레이 (HAT + 32CH 릴레이 보드)

| # | 할 일 | 명령 / 확인 | 정상 |
|---|---|---|---|
| 1 | HAT 만, 전원 박스 OFF | `i2cdetect -y 1` | `20`, `24` |
| 2 | 모두 끄고 리본(HAT J2 ↔ 보드 J33, 1번 핀 방향), J3 5 V, J34 비움 → Pi 켬 → 전원 박스 ON → J3 5.0~5.1 V | `cp hardware/io_node_rev_b.json io_node.json && python -m cmysim.relay_ctl scan` | `0x20, 0x24` |
| 3 | 네 ULN2803·두 칩 | `python -m cmysim.relay_ctl walk 1 1 9 17 25` | 1→9→17→25 딸깍, `⚠` 없음 |
| 4 | 접점 도통 | `python -m cmysim.relay_ctl on 1` 켠 채 멀티미터 도통: J34-L ↔ J1-L | 삐 / Enter 로 끄면 무음 |
| 5 | 밸브 이름으로 | `python -m cmysim.relay_ctl seq "XV-101:2,XV-102:2,XV-103:2"` | 1·2·3 차례로 |
| 6 | 전원 여유 | `python -m cmysim.relay_ctl on inst` 로 다 켠 채 J3 ≥ 4.75 V 1~2분 | 경고 없음 |

실패 시: 소리 없음 → J3 5 V·리본·리본 180°. 1 켜면 17 도 → 점퍼 같음. `⚠ 핀 Low` → 그 MCP 핀 브리지.

## 2단계. 제어 루프 전체를 돌리되 밸브만 실제 (MCC 없이)

터미널 1:

```bash
python -m cmysim.io_node_main run --sim --sim-camera --relay-only -v
```

터미널 2 (운전 콘솔 — 사람이 직접):

```bash
python -m cmysim.io_ctl --io-ip 127.0.0.1 shell
```

```
io> status
io> prime P-101 30 120      ← arm + 허가 + XV-101(릴레이 1) 열림 + 30 스트로크 (펌프는 시뮬)
io> wait P-101
io> valve XV-101 close
io> q                       ← SAFE
```

릴레이 1 이 prime 에서 켜지고 close 에서 꺼지면 "제어기 명령 → I/O 노드 → 릴레이" 경로가 끝까지 통한 것이다.
자동 제어기까지 보려면 터미널 2 대신: `echo '{"kind":"telemetry"}' > camera.json && python -m cmysim.ai_node_main --io-ip 127.0.0.1 --camera camera.json --target "#5A8F7B"` → PRIME 에서 릴레이 1·2·3 ON, DOSE 끝 OFF, DONE 에서 SAFE.

## 3단계. MCC 118 + MCC 152 ×2 (+ MCC 134) 쌓기

1. 전원 전부 OFF. 릴레이 HAT 를 빼고, 아래부터 MCC 118(주소 0) → MCC 152 a(2) → MCC 152 b(3) → MCC 134(4, 있으면) → **릴레이 HAT 맨 위**(관통 헤더가 없어서). 점퍼는 [BOARDS.md](BOARDS.md) 2b.
2. Pi 켜고:

```bash
cd ~/daqhats 2>/dev/null || (git clone https://github.com/mccdaq/daqhats ~/daqhats && cd ~/daqhats && sudo ./install.sh)
sudo daqhats_read_eeproms && daqhats_list_boards
i2cdetect -y 1
```

   `daqhats_list_boards` 에 보드가 주소와 함께 전부, `i2cdetect` 에 `20 22 23 24` (0x22·0x23 = MCC 152). 릴레이 HAT 주소와 겹치지 않는지 확인.
3. 보드별 단독 시험 (부하 없이):

```bash
python -m cmysim.io_node_main list
python -m cmysim.io_node_main bench dio 4 1            # MCC 152 a DIO4 (P-101 펄스 핀) = 3.3 V → LED+1k 로 확인
python -m cmysim.io_node_main bench blink 4
python -m cmysim.io_node_main bench dio 4 1 --board mcc152#2
python -m cmysim.io_node_main bench read               # MCC 118 CH4(1.5 V 건전지로 시험), MCC 134 온도
python -m cmysim.io_node_main bench safe
```

4. 채널보드 rev B 가 있으면 MCC 152 a 의 J4 에 DIO4~7·GND 를 잇고, PC817 출력(J5~J8)을 멀티미터 다이오드 모드로: `bench dio 4 1` 때 도통, 0 때 개방.

## 4단계. 실보드 I/O 노드 + 운전 콘솔

```bash
python -m cmysim.io_node_main run --pump-mode pulse -v          # 터미널 1
python -m cmysim.io_ctl --io-ip 127.0.0.1 shell                 # 터미널 2
```

```
io> arm
io> enable on            ← Pause 접점(릴레이 HAT 가 아니라 MCC 152 a DIO7, b DIO4/5 의 PC817) 닫힘
io> valve XV-101 open    ← 릴레이 1
io> pulse P-101 60       ← MCC 152 a DIO4 에 60 spm 펄스 → LED 깜빡임 / 펌프 Contact 입력
io> pulse P-101 0
io> valve XV-101 close
io> safe
```

펌프를 실제로 붙이기 전에 LED 로 펄스를 확인하고, 펌프를 붙인 뒤에는 `dose P-101 100 120` 으로 100 스트로크를 보내 비커 질량으로 0.19 mL/스트로크를 실측한다. 그 값을 `config.py` 의 `stroke_mL` 에 반영.

## 5단계. 솔레노이드·24 V·펌프 연결 (현장)

[SITE_HOOKUP.md](SITE_HOOKUP.md) ⑤·⑧ 순서. 밸브 보드 ← 릴레이 보드 J1~J3 (L/N), J34 ← +24 V/GND, 펌프 Pause·External contact ← 채널보드 PC817. 처음은 물로 프라이밍(`prime P-10n 200 120`), 그다음 카메라 보정([CAMERA_CALIBRATION.md](CAMERA_CALIBRATION.md)), 그다음 `ai_node_main` 폐루프.

## 소프트웨어 지도 (어느 파일이 무엇을 하나)

| 층 | 모듈 | 역할 |
|---|---|---|
| 하드웨어 추상 | `daqhats_hal.py` (`DaqHatsHAL`, `MCP23017Relays`, `IOConfig`) | MCC 보드·릴레이 HAT 를 같은 인터페이스로. 펄스·밸브·운전허가·아날로그 입력·안전 순서 |
| 노드 | `nodes.py` (`IONode`) | 명령 처리, 인터록(밸브 닫힘/허가 OFF 시 거부), 워치독 1 s, 스트로크 계수 도징, 텔레메트리 10 Hz, SAFE |
| 통신 | `zmq_bridge.py` | PUSH/PULL 5555(명령), PUB/SUB 5556(텔레메트리), JSON |
| 제어 | `control.py` (`Controller`) | PLAN→PRIME→DOSE→SETTLE→MEASURE→TRIM→DONE, ĉ 역산, ΔE2000, 트림 |
| 광학 | `optics.py`, `gamut.py`, `camera.py`, `camera_tools.py` | Beer–Lambert, NNLS, 색역, RealSense, 보정 |
| 실행 파일 | `io_node_main.py`, `ai_node_main.py`, `io_ctl.py`, `relay_ctl.py`, `ui.py` | I/O 노드, AI 노드, 운전 콘솔, 릴레이 단독 도구, 시뮬레이터 UI |
| 설정 | `hardware/io_node_rev_b.json`, `config.py` | 주소·핀·릴레이 매핑 / 펌프·반응기·카메라 상수 |
