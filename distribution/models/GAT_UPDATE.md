# NeuroPAL GAT model update

This pack pairs the October 29, 2026 checkpoint with its three-scale GAT and
histogram reference from the pinned `null_training` research source.

## Use in NeuroPAL ID

1. Extract this ZIP into a folder you can keep.
2. In **Tools > Models & runtimes**, select **GAT Auto-ID** and choose the **Source**
   folder `source/GAT-NeuroPAL` and the **Checkpoint** folder `models/gat`.
   Keep your existing GAT Python runtime. If you are starting without one,
   install the managed GAT runtime first, then choose these two folders.
   Click **Apply** to validate and save the selection.
3. Open a raw NeuroPAL color stack with calibrated voxel sizes and the correct
   red, green, blue and, if available, white channel mapping. Detect neurons
   or load their centers, then run **Auto-ID** with **GAT** selected.
   GAT runs the matched preprocessing on its own copy. It leaves image pixels
   and manual IDs intact. Centers predicted as background remain available
   for manual review.

## Histogram matching from the command line

Use the same GAT Python environment. From the extracted folder, pass a raw
NumPy array with axes **Y, X, Z, channel**, with channels in RGB or RGBW order.

```sh
python source/GAT-NeuroPAL/run_app_volume_inference.py \
  --volume-npy raw_rgbw.npy --output-npy matched_rgbw.npy
```

For a MATLAB v7 file with the raw array stored in a variable named `volume`,
use `--volume-mat raw_rgbw.mat` in place of `--volume-npy raw_rgbw.npy`.
The output has the same shape and axis order and stores intensities from 0 to 1.
It includes median denoising, per-channel normalization, Rosin thresholding,
and the RGB histogram match. The app's GAT continues through smoothing,
contrast stretching, gamma adjustment, resampling and closing for inference.

The histogram script uses the GAT runtime's NumPy, SciPy, scikit-image and
PyNWB dependencies. Model inference also needs PyTorch and PyTorch Geometric.
The model pipeline uses the loaded region and the supplied neuron centers.
The research NWB loader's dataset-specific, annotation-guided crop is skipped.
