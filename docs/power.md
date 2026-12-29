# Low-power firmware and power measurement

This document describes the cumulative low-power builds (`lp=0..5`, `lp=5`
being the final firmware), the measured per-frame timing, the power estimate,
the measured battery current of the whole board at 15 fps and the battery life.

## Builds

`make all board=EVBTINY lp=N` (N = 0..5, cumulative) or `firmware/build_lp.sh`
(clean build of every step → `firmware/bin/lp/edgeguard_lp<N>.bin`; the SDK does not
rebuild when only CFLAGS change). `lp=5` is the full EG_LOW_POWER build.
`firmware/build_lp.sh 5 uart` → `edgeguard_lp5_uart.bin` with the UART log (bench
check only, never for current measurements).

| lp | Adds | Code / bss | SRAM cuts on |
|---|---|---|---|
| 0 | Bench firmware: UART log, PC preview, 15 fps, BLE advertising every 300 ms | 53.9 k / 37.2 k | 23 / 32 |
| 1 | printf compiled out (`uart_printf=0`, UART clock off), no crossing LED | 49.7 k / 37.3 k | 22 |
| 2 | No PC link: SPIS DMA off, no preview buffer (19.2 kB), no PC commands, no frame statistics; RTC tick 1 s | 49.0 k / 14.6 k | 16 |
| 3 | Frame readout waited for in `LOW_POWER_CLOCK_SLOW_MODE` (CPU halted, PLL slowed, as in the vendor example) instead of a 1 ms polling loop | 49.2 k / 18.6 k | 17 |
| 4 | BLE heartbeat timed by the RTC | 49.7 k / 18.1 k | 17 |
| 5 | BLE in bursts: advertise 2 s after each message, then `ADV_STOP`; heartbeat 30 s (receiver: `--heartbeat 30`) | 49.8 k / 17.9 k | 17 |

Present in every build, lp=0 included: deep sleep between frames (PLL off,
NNPA data buffers shut down by the SDK), sleep during inference, VDD 0.8 V
(the minimum in the product spec) at 40 MHz.
SPIS and DBGM clocks stay on in every build, as in the vendor examples
(debug/flash access). They are gated with everything else during sleep.

Not changed:
- **nRF advertising interval.** The nRF app always advertises at 300 ms:
  `ADV_INTERVAL_MS_NORMAL` (1.8 s) is never used, and no SPI opcode sets the
  interval. Bursts are the only lever without reflashing the nRF.
- **HFCLK.** At 20 MHz the inference would take about 64 ms instead of 32 ms
  with similar dynamic energy, plus more leakage time: 40 MHz is kept.

## Fixes found on the bench (all builds)

- **RTC ticks stopped.** The SDK's RTC handler never clears
  `RTC_INT_STATUS`, so the tick counter froze after some minutes (`rtc=`
  stuck after a few minutes). That also disabled the sleep backstop. `main.c` now has its own
  handler (clear, count, reload), plus a once-per-frame poll that recovers a
  compare event lost while another interrupt was being serviced.
- **The RTC runs at 16384 Hz, not 32768.** The nRF's LF clock output
  toggles a pin on each 32 kHz tick, so the frequency is halved. The SDK's
  RTC times were 2× too long (250 ms ticks were really 500 ms).
  `EG_LF_HZ 16384` corrects our own uses. Measured: 166.4 k counts in 10.15 s.

Bench result after the fix, lp=5 with the UART log: ticks every 1.0 s,
heartbeat every 30.5 s, advertising off 1.5–2 s after each message, crossing
counted and its `C` message sent in the same frame, 0 skipped frames.

## Measured per-frame timing (lp=5, RTC at 16384 Hz)

| Phase | Time per frame |
|---|---|
| Readout wait: wake on the exposure pin → frame in NNPA memory | 69.1 ms |
| Inference (NNPA, CPU in `LOW_POWER_INFERENCE_MODE`) | 32.2 ms |
| Post-processing: detect, gate, track, background update | 5.7 ms |
| UART log in lp=0 (≈195 chars/frame at 115200 with 2 gated boxes, busy-wait flush) | ≈17 ms (estimate) |

These times were measured at low frame rates (1–4 fps); the readout wait is
mostly exposure and becomes shorter at 15 fps (below).

## Final frame rate: 15 fps

The final version runs **15 fps** all the time (ASYGN's bike counter also
runs 15 fps on this chip, at 200 MHz).

**Measured on the board:** 15.03 fps on average (14.89–15.09) during the
100 clips of the evaluation, 0.09 % of frames skipped (bench firmware with the
UART log, 40 MHz, 0.8 V).

The 69.1 ms readout wait above was measured at 1–4 fps from the exposure pin
and is mostly exposure, which the sensor shortens when the frame period is
shorter. At 15 fps (66.7 ms per frame) the 40 MHz pipeline (inference 32 ms +
post-processing 6 ms) ends before the next readout starts.

A higher clock was not needed for 15 fps. It stays available
(`make ... hfclk=N`, `vdd=V`) to test rates above 15 fps; inference time scales
as 1.27 M cycles / clock (16 ms at 80 MHz, 6.4 ms at 200 MHz). Each boot
prints `EG_CLOCK hfclk=… vdd=… fps=…`.

Final low-power build, 15 fps all the time:

```bash
make -C firmware clean && make -C firmware all board=EVBTINY lp=5
```

Bench check of the same firmware with the UART log on (lp=5 has no PC link):

```bash
make -C firmware clean && make -C firmware all board=EVBTINY lp=5 lp_uart=1
```

**No idle mode.** The final firmware runs 15 fps all the time, so that every
walker is seen from the first frame in view. Lowering the frame rate while
nobody is in view remains a way to reduce the total power.

**Power at 15 fps (estimate).** Energy per inference does not depend much on
the clock at a fixed voltage (compiler: 68.7 µJ at 0.8 V; with the 2.1 mA of
the product specification for continuous inferences: 32.2 ms × 2.1 mA × 0.8 V
= 54 µJ). The camera figure is fitted on the PAG7830LT, a sibling sensor (no
PAG7920LT figure is published). Always active at
15 fps: core ≈ 15 × (54 µJ inference + ≈15 µJ readout wait + ≈5 µJ
post-processing) ≈ 1.1 mW, camera 0.23 mW, nRF 0.05 mW: **≈ 1.4 mW**,
≈ 1.6 mW at the battery with η 0.85. Measured below: 2.05–2.20 mW. The
estimate leaves out regulator losses, LEDs and leakage, and a higher `vdd` raises every energy term by (V/0.8)².

## Measured: battery current at 15 fps

| | Value |
|---|---|
| Firmware | final firmware of this repository (`make all board=EVBTINY lp=5`): 15 fps, 40 MHz, 0.8 V core, deployed Aidge model |
| Supply | MIKROE-1120 Li-polymer battery, 3.7 V nominal, 2000 mAh |
| Battery current | **0.555–0.595 mA** (≈ 0.57 mA), measured with a multimeter |
| Battery power at 3.7 V nominal | **2.05–2.20 mW** (≈ 2.1 mW) |

This is the whole board seen from the battery: regulators, LEDs, camera, nRF
and leakage included. Power scales with the actual battery voltage (a charged
Li-po is near 4.2 V, ≈ 2.3–2.5 mW at the same current if the current does not
drop). The estimate above (≈ 1.4 mW at the rails, ≈ 1.6 mW with η 0.85, i.e.
≈ 0.44 mA at 3.7 V) is ≈ 25–35 % below the measurement: the difference is
what the model leaves out (regulator efficiency, board LEDs, leakage).

## Battery life

On this battery at the measured current: 2000 mAh / 0.555–0.595 mA =
140–150 days (≈ 126–135 days with 90 % usable capacity).
