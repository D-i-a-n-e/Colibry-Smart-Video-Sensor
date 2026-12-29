# Models

| File | Description |
|---|---|
| `edgeguard_v3_aidge.nnpa` | **Deployed model** (architecture `eg_v2`), quantized (8-bit per-tensor) and exported by the Aidge flow (`training/gpu/aidge_flow.py`, `aidge_export_colibry`), written to flash at `0x20000`; model ID `0x4934` |
| `edgeguard_v3_uint8.tflite` | the same network quantized with TensorFlow Lite (uint8 per-tensor): the model that was on the board when the `tflite_4fps` and `tflite_8fps` clip series were recorded, used by `tools/clip_replay.py` to replay those clips |

`edgeguard_v3_aidge.nnpa` is byte-identical to
`results/archs/eg_v2/aidge_export/dnn/aidge_model_bitstream.nnpa`; the Aidge
model it was compiled from is defined by the run folder `results/archs/eg_v2`
(trained weights `best.pt`, calibration images, settings in `aidge.json`) and
is run on the PC with the model specification `aidge:results/archs/eg_v2`.

Details: [`docs/model.md`](../docs/model.md).
