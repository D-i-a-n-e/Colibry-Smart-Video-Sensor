# Architecture comparison

F1: person detection at IoU >= 0.5 with the firmware post-processing; score threshold chosen on COCO val. 'test' = the repository evaluation set dataset/ (not used for training nor for the threshold). NNPA energy and cycles: ColibryNPU compiler estimates; latency at 40 MHz; 'inference + post': NNPA inference time plus the firmware post-processing (5.7 ms, measured on the board, docs/power.md), to compare with the 66.7 ms of a frame at 15 fps. eg_v2 runs at 15.03 fps on the board (docs/evaluation.md).

| run | params | M MAC | uJ/inf | mW@10fps | NNPA ms@40MHz | inference + post ms@40MHz | COCO val F1 | thr | test F1 | test exact | test ±1 | test MAE | Aidge PTQ test F1 | Pareto |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| eg_xs | 7845 | 9.27 | 33.6 | 0.34 | 15.5 | 21.2 | 0.414 | 0.4 | 0.763 | 0.55 | 0.91 | 0.541 | 0.73 | yes |
| **eg_v2 (deployed)** | 16133 | 19.18 | 68.7 | 0.69 | 31.7 | 37.4 | 0.537 | 0.5 | 0.822 | 0.622 | 0.964 | 0.414 | 0.816 | yes |
| eg_s | 31845 | 37.59 | 133.1 | 1.33 | 61.5 | 67.2 | 0.6 | 0.6 | 0.853 | 0.613 | 0.973 | 0.414 | 0.857 | yes |
| eg_m | 53941 | 63.69 | 223.5 | 2.23 | 103.3 | 109.0 | 0.639 | 0.6 | 0.853 | 0.685 | 0.946 | 0.369 | 0.875 | yes |
| ir_s | 61805 | 72.62 | 251.0 | 2.51 | 116.0 | 121.7 | 0.641 | 0.6 | 0.891 | 0.676 | 0.973 | 0.351 | 0.878 | yes |
| eg_l | 109637 | 129.94 | 451.0 | 4.51 | 208.4 | 214.1 | 0.677 | 0.6 | 0.91 | 0.73 | 0.982 | 0.288 | 0.902 | yes |
| ir_m | 117797 | 138.91 | 477.5 | 4.78 | 220.6 | 226.3 | 0.666 | 0.6 | 0.882 | 0.658 | 0.973 | 0.369 | 0.874 |  |
| bike | 127381 | 152.85 | 521.6 | 5.22 | 241.0 | 246.7 | 0.684 | 0.6 | 0.908 | 0.721 | 0.982 | 0.297 | 0.907 | yes |

Best COCO val F1 with at most 200 uJ per inference: eg_s, F1 0.6 at threshold 0.6, 133.1 uJ = 1.33 mW at 10 FPS. Deployed: eg_v2, the lightest architecture above 0.80 test F1 whose inference and post-processing fit in a 15 fps frame (66.7 ms) at 40 MHz (docs/model.md, section 8).
