# TankTrouble Solo Lab

用代码开车（坦克）的实验项目，**只跑本地单机**：要么和游戏自带的 AI 对打，要么在离线的
炮弹躲避模拟器里练习。

英文版见 [README.md](README.md)。

仓库里有三样东西：

1. **Python autopilot vs 内置 AI**：Playwright 起一个本地 1 人局，从页面里读真实状态，
   通过 stdin/stdout 的 JSON 行协议喂给策略进程，再把策略的答案变成真实的鼠标/键盘输入。
2. **页内 JS autopilot**：`js/autopilot.js` 是自包含的单文件，直接粘进游戏页面的控制台就能
   从页面内部驱动坦克，并画出预测弹道。
3. **躲避训练场**：`scripts/dodge_train.py` 是纯 Python 模拟器，往真实地图里放 N 颗炮弹，
   目标活 60 秒；活过就 +5 颗，死了就用同样的数量重来。

不联机、不进线上房间、不打真人。

![页内 autopilot 叠加层](assets/overlay.png)

> 非官方项目，与 TankTrouble 官方无关。仓库不包含任何游戏素材，脚本只驱动你自己浏览器里
> 运行的游戏。

## 快速开始

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python3 -m playwright install chromium
```

### 1. 看策略打内置 AI

```bash
# 带窗口，叠加层显示策略的预测弹道
python3 scripts/solo.py --policy policies/hunter.py --rounds 5 --watch

# 无头 + 录像 + 记录 JSONL
python3 scripts/solo.py --policy policies/hunter.py --rounds 2 \
        --video ./video --log /tmp/solo.jsonl
```

胜负**按坦克的 `alive` 判定**，不看计分板：本地局里计分板的玩家 id 和坦克对不上，开发过程中
被它骗出过假的胜率。

### 2. 把 autopilot 粘进页面

打开游戏，进 **1 player → 鼠标 → Local game**，等倒计时结束，把 `js/autopilot.js` 的
全部内容粘进控制台。1.5 秒后自动开始，左上角出现叠加层。

```js
__auto.status()   // {running, pid, round, ticks, shots, mode, ...}
__auto.stop()
__auto.start()
```

细节和常见"没反应"的原因见 [docs/IN_PAGE_AUTOPILOT.md](docs/IN_PAGE_AUTOPILOT.md)。

### 3. 躲避训练场

```bash
python3 scripts/dodge_train.py --bullets 100 --step 5 --seconds 60 --tries 3
```

纯模拟，不需要浏览器。默认会从 `--log` 指向的录像里取真实地图，取不到就合成一张。
想用真实地图就先录一局：

```bash
python3 scripts/solo.py --policy policies/hunter.py --rounds 1 --log /tmp/solo.jsonl
python3 scripts/dodge_train.py --bullets 100 --log /tmp/solo.jsonl
```

当前结果见 [reports/dodge_training.md](reports/dodge_training.md)。

## 目录

| 路径 | 作用 |
|---|---|
| `scripts/driver.py` | 页面驱动：注入 adapter、快照、应用输入、策略 RPC |
| `scripts/solo.py` | 1 人本地局对内置 AI，按 `alive` 计胜负 |
| `scripts/dodge_train.py` | 离线躲避模拟器 + 死亡报告 |
| `scripts/replay.py` | 离线回放录好的 JSONL 对局 |
| `scripts/make_viewer.py` | 把躲避录像转成单文件 HTML 回放 |
| `scripts/test_auto.py` | 页内 JS autopilot 的无头冒烟测试 |
| `scripts/measure_dynamics.py` | 从真实对局拟合加速度/阻力/极速 |
| `scripts/measure_turn.py` | 用脚本化相位拟合转向速度与加速度 |
| `js/adapter.js` | 页内适配层：`TT.snapshot()`、`TT.inputs()`、`TT.track()`、叠加层 |
| `js/autopilot_core.js` | 页内策略（主要逻辑都在这里） |
| `js/autopilot.js` | `adapter.js` + `autopilot_core.js` 的单文件 bundle |
| `policies/*.py` | 说 JSON 行协议的 Python 策略 |
| `docs/` | 架构、协议、测量、页内使用说明 |
| `reports/` | 生成的训练报告 |

## 实测结论（摘要）

完整数据和注意事项在 [docs/MEASUREMENTS.md](docs/MEASUREMENTS.md)。

- 坦克转向约 5.8 rad/s，前进极速约 330 u/s，倒车约 300 u/s。第一版规划器的常数两项都差
  了大约一倍。
- 炮弹落点预测误差随时间近似线性增长：0.1 s 约 8 u，0.4 s 约 24 u，1.0 s 约 58 u
  （p90 207 u）。所以威胁窗口超过 1 秒就不可信了。
- 对内置 AI 的胜率大约一半，但批次之间波动极大（样本小，10–50 局）。瓶颈是躲避不是瞄准：
  大多数死亡发生在已经进入躲避状态之后，其中相当一部分是被自己反弹回来的炮弹打死的。
- 躲避训练场在"公平开局"下 100 颗可活满 60 s（5 个种子），105 颗也活满了；不公平开局下
  物理上无解——单位时间的弹幕通量超过了地图面积。

## 已知限制

- 页内 JS 版是 Python 策略的移植，稍弱一些。
- 长距离反弹球偶尔还是会打死自己；`selfDanger()` 会把 7 秒内回到自身 64 u 内的弹道判为
  危险，但预测精度取决于墙体模型。
- 本地局的相机是全场视角，录出来的单人局画面偏小，需要的话自己裁剪。
- 开发环境是 Linux + Chromium；菜单点击坐标按 1280x900 视口写死。

## 许可

MIT，见 [LICENSE](LICENSE)。
