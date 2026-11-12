#!/usr/bin/env python3
"""Run the pinned three-scale GAT on an app volume, or export its histogram match."""
import argparse
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import sys

import numpy as np
from scipy.io import loadmat, whosmat

import config
from data import preprocessing as prep

SOURCE = Path(__file__).resolve().parent
prep.REFERENCE_FG_PATH = str(SOURCE / config.REFERENCE_FG_PATH)
MAX_CENTERS = 600
MAX_BATCH_EDGES = 16_384
PATCH_BATCH_SIZE = 8


def progress(message):
    print(f'NEUROPAL_PROGRESS: {message}', flush=True)


def validate_volume_shape(shape, spacing=None):
    if len(shape) != 4 or shape[-1] not in (3, 4) or min(shape) < 1:
        raise ValueError('Expected a nonempty Y × X × Z × 3 (RGB) or × 4 (RGBW) volume.')
    voxels = math.prod(shape[:3])
    if spacing is not None:
        spacing = np.asarray(spacing, dtype=float).reshape(-1)
        if spacing.size != 3 or not np.isfinite(spacing).all() or np.any(spacing <= 0):
            raise ValueError('Provide three positive, finite X/Y/Z voxel sizes in micrometers.')
        ratios = spacing / config.STANDARD_RESOLUTION_UM
        target = np.asarray(shape[:3], dtype=float) * ratios[[1, 0, 2]]
        if not np.isfinite(target).all() or np.max(target) > 2**31 or np.any(target <= 0.5):
            raise ValueError('The voxel sizes yield an invalid resampled volume. Check the image calibration.')
        voxels = max(voxels, math.prod(round(float(size)) for size in target))

    # Bound full-volume work before reading the image. Reserve room for the
    # runtime and allow for multiple float arrays and the CDF scratch space.
    budget_mib = float(os.environ.get('NEUROPAL_MAX_JOB_MIB', '6144'))
    if voxels * 80 + 512 * 1024**2 > budget_mib * 1024**2:
        raise ValueError(
            f'GAT preprocessing would exceed the {budget_mib} MiB job budget. '
            'Check the voxel sizes or crop to a smaller volume and retry.'
        )


def preprocess_volume(volume, dataset_id, spacing=None, records=()):
    """Apply the pinned NWB pipeline to an already ordered raw RGB(W) array."""
    validate_volume_shape(volume.shape, spacing)
    if volume.dtype.kind not in 'uif' or not np.isfinite(volume).all() or volume.min() < 0:
        raise ValueError('Provide raw, finite, nonnegative image intensities.')

    data = np.ascontiguousarray(volume.transpose(3, 2, 0, 1))
    if data.shape[0] == 3:
        rgbw = np.zeros((4, *data.shape[1:]), dtype=data.dtype)
        rgbw[:3] = data
        data = rgbw

    # Keep the order and parameters of get_preprocessed_volume. The app
    # provides the channel mapping and the region to process.
    progress('Denoising, estimating background, and matching RGB histograms')
    data = prep.median_denoise(data, kernel_xy=config.KERNEL_XY, kernel_z=config.KERNEL_Z)
    data = prep.apply_per_channel_data_range_norm(data, dataset_id)
    data = prep.apply_background_threshold_rosin(data, dataset_id)
    data = prep.apply_histogram_matching(data)
    if spacing is None:
        return data, records

    progress('Smoothing and resampling the matched volume')
    data = prep.median_denoise(data, kernel_xy=config.KERNEL_XY_PART2, kernel_z=config.KERNEL_Z_PART2)
    data = prep.apply_bilateral_smoothing(
        data, sigma_color=config.BILATERAL_SIGMA_COLOR, sigma_spatial=config.BILATERAL_SIGMA_SPATIAL
    )
    data = prep.apply_contrast_stretch(data, ceiling_percentile=config.CONTRAST_STRETCH_CEILING_PERCENTILE)
    data = prep.apply_slope_shape_gamma_correction(data, target_k_norm=config.SLOPE_TARGET_K_NORM)
    data, records = prep.apply_zoom(data, records, spacing)
    data = prep.apply_morphological_closing(
        data, close_radius_xy=config.CLOSING_RADIUS_XY, close_radius_z=config.CLOSING_RADIUS_Z
    )
    if not np.isfinite(data).all():
        raise ValueError('Preprocessing produced nonfinite pixels. Check the source image and voxel sizes.')
    return data, records


def build_model_and_predictor(args):
    """Load a compatible checkpoint using its saved architecture and class map."""
    import torch
    from inference import Predictor
    from models.model import ModelConfig, NeuronGAT
    from models.patch_cnn import PatchCNNConfig
    from utils.neuron_classes import get_num_classes

    reference = Path(prep.REFERENCE_FG_PATH)
    manifest_path = SOURCE / 'neuropal_gat_volume.json'
    if not reference.is_file():
        raise ValueError('The GAT histogram reference is missing. Choose the complete GAT source folder.')
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text())
        if hashlib.sha256(reference.read_bytes()).hexdigest() != manifest['reference_sha256']:
            raise ValueError('The GAT histogram reference checksum failed. Re-extract the model pack.')

    checkpoint = Path(args.checkpoint_path)
    if checkpoint.is_dir():
        checkpoint /= 'best_model.pt'
    run_dir = checkpoint.parent
    with (run_dir / 'train_config.json').open() as handle:
        training = json.load(handle)
    constants = training['preprocessing_constants']
    if training['model_type'] != 'gat' or any(
        value != json.loads(json.dumps(getattr(config, key, None))) for key, value in constants.items()
    ):
        raise ValueError('The checkpoint does not match this GAT source and preprocessing.')
    model_config = dict(training['model_config'])
    patch_config = dict(model_config.pop('patch_cnn_config'))
    patch_sizes = [tuple(size) for size in patch_config['patch_size_vox']]
    if (patch_sizes != config.DEFAULT_PATCH_SIZE_VOX or patch_config['n_channels'] != config.N_CHANNELS
            or model_config['n_classes'] != get_num_classes(
                training['null_patch_fraction'] > 0, training['unknown_class_rate'] > 0)):
        raise ValueError('The checkpoint patch scales, channels, or classes do not match this GAT source.')
    patch_config['patch_size_vox'] = patch_sizes

    # Keep CPU thread counts small on interactive machines.
    torch.set_num_threads(min(2, os.cpu_count() or 1))
    torch.manual_seed(training['seed'])
    device = torch.device(args.device or 'cpu')
    model = NeuronGAT(ModelConfig(**model_config, patch_cnn_config=PatchCNNConfig(**patch_config)))
    state = torch.load(checkpoint, weights_only=True, map_location='cpu')
    model.load_state_dict(state['model_state_dict'], strict=True)
    model.to(device).eval()
    predictor = Predictor(
        model, device=device, radius_um=training['radius_um'], sigma_um=training['sigma_um'],
        mc_samples=args.mc_samples, confidence_threshold=args.confidence_threshold,
        uncertainty_threshold=args.uncertainty_threshold, quality_threshold=args.quality_threshold,
    )
    return predictor, run_dir, checkpoint, training


def load_app_request(path):
    header = {name: shape for name, shape, _ in whosmat(path)}
    if not {'volume', 'positions_yxz', 'scale_um_xyz'} <= header.keys():
        raise ValueError('The MATLAB request is missing the image, centers, or voxel sizes.')
    positions_shape = header['positions_yxz']
    if len(positions_shape) != 2 or positions_shape[1] != 3 or not 1 <= positions_shape[0] <= MAX_CENTERS:
        raise ValueError(f'Provide 1–{MAX_CENTERS} neuron centers as an N × 3 Y/X/Z array.')
    metadata = loadmat(path, variable_names=('positions_yxz', 'scale_um_xyz'))
    spacing = metadata['scale_um_xyz'].reshape(-1)
    validate_volume_shape(header['volume'], spacing)
    centers = metadata['positions_yxz']
    if not np.isfinite(centers).all() or np.any(centers < 1) or np.any(centers > header['volume'][:3]):
        raise ValueError('Every neuron center must be inside the image in one-based Y/X/Z coordinates.')
    return loadmat(path, variable_names=('volume',))['volume'], centers, spacing


def make_sample(volume, centers_yxz, spacing, dataset_id):
    from models.patch_cnn import extract_all_patches

    xyz = centers_yxz[:, [1, 0, 2]] - 1
    records = [dict(x_aniso=x, y_aniso=y, z_aniso=z) for x, y, z in xyz]
    data, records = preprocess_volume(volume, dataset_id, spacing, records)
    centers = np.array([[r['x_aniso'], r['y_aniso'], r['z_aniso']] for r in records], dtype=np.float32)
    patches = extract_all_patches(data, centers[:, [2, 1, 0]].astype(np.int32), config.DEFAULT_PATCH_SIZE_VOX)
    return prep.NeuronSample(
        patches_list=patches, coords_vox=centers.astype(np.int32),
        coords_um=centers * np.array(config.STANDARD_RESOLUTION_UM, dtype=np.float32),
        labels=[None] * len(centers), neuron_names=['unknown'] * len(centers), animal_id='app_volume',
    )


def pool_patch_features(patch_cnn, patches_list):
    import torch

    features = []
    # The convolution and pooling blocks are deterministic. Compute them
    # once per neuron; keep the learned projection and dropout in each graph.
    with torch.no_grad():
        for cnn, patches in zip(patch_cnn.cnns, patches_list):
            device = next(cnn.parameters()).device
            pooled = []
            for offset in range(0, len(patches), PATCH_BATCH_SIZE):
                batch = torch.from_numpy(patches[offset:offset + PATCH_BATCH_SIZE]).to(device)
                pooled.append(cnn.pool(cnn.conv2(cnn.conv1(batch))).flatten(1).cpu())
            features.append(torch.cat(pooled))
    return features


def attach_pooled_features(graph, index, sample, features, radius_um):
    # The pinned graph builder orders the center first and preserves the
    # original order of the other centers within its radius.
    coords = sample.coords_um
    distances = np.linalg.norm(coords - coords[index], axis=1)
    neighbors = np.flatnonzero(distances <= radius_um)
    order = np.r_[index, neighbors[neighbors != index]]
    if not np.array_equal(coords[order], graph.coords_um.numpy()):
        raise RuntimeError('GAT graph node order does not match the pinned source.')
    graph.patches_list = [values[order] for values in features]


def predict_batch(predictor, graphs, indices):
    from torch_geometric.data import Batch
    from utils.neuron_classes import get_index_class

    batch = Batch.from_data_list(graphs).to(predictor.device)
    pred = predictor.model.predict(
        batch, mc_samples=predictor.mc_samples, confidence_threshold=predictor.confidence_threshold,
        uncertainty_threshold=predictor.uncertainty_threshold, quality_threshold=predictor.quality_threshold,
    )
    scores, classes = pred.class_probs.topk(5, dim=1)
    for index, values, names, variance in zip(
        indices, scores.cpu().tolist(), classes.cpu().tolist(), pred.uncertainty.cpu().tolist()
    ):
        labels = [get_index_class(value) for value in names]
        yield dict(
            neuron_idx=index, predicted_class=labels[0], confidence=values[0],
            top5_classes=','.join(labels), top5_probs=','.join(map(str, values)),
            uncertainty=variance if np.isfinite(variance) else 0,
        )


def predict_sample(predictor, sample, training, args):
    from torch.nn import ModuleList
    from utils.graph_builder import build_graph_from_sample

    patch_cnn = predictor.model.patch_cnn
    original_cnns = patch_cnn.cnns
    features = pool_patch_features(patch_cnn, sample.patches_list)
    patch_cnn.cnns = ModuleList([cnn.head for cnn in original_cnns])
    rows = []
    graphs = []
    indices = []
    edges = 0
    try:
        for index in range(sample.n_neurons):
            result = build_graph_from_sample(
                sample, index, radius_um=predictor.radius_um, sigma_um=predictor.sigma_um,
                include_center_distance=training['include_center_distance'],
            )
            if not result.ok or result.value.num_nodes - 1 < args.min_neighbors:
                rows.append(dict(neuron_idx=index, predicted_class='FAILED', confidence=0,
                                 reason=result.error if not result.ok else 'Insufficient neighbors'))
                continue

            graph = result.value
            if graph.num_edges > 4 * MAX_BATCH_EDGES:
                raise ValueError('A GAT neighborhood is too dense. Check voxel sizes and overlapping detections.')
            if graphs and (len(graphs) >= args.batch_size or edges + graph.num_edges > MAX_BATCH_EDGES):
                rows.extend(predict_batch(predictor, graphs, indices))
                graphs, indices, edges = [], [], 0
            attach_pooled_features(graph, index, sample, features, predictor.radius_um)
            graphs.append(graph)
            indices.append(index)
            edges += graph.num_edges
        if graphs:
            rows.extend(predict_batch(predictor, graphs, indices))
    finally:
        patch_cnn.cnns = original_cnns
        predictor.model.eval()
    return sorted(rows, key=lambda row: row['neuron_idx'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--request_mat', type=Path, help='MATLAB auto-ID request')
    mode.add_argument('--volume-npy', type=Path, help='Raw Y/X/Z/RGB(W) NumPy array for histogram matching')
    mode.add_argument('--volume-mat', type=Path, help='MATLAB v7 file with a raw Y/X/Z/RGB(W) variable named volume')
    parser.add_argument('--output-npy', type=Path, help='Histogram-matched Y/X/Z/RGB(W) float32 output')
    parser.add_argument('--dataset_id', default='000981')
    parser.add_argument('--checkpoint_path')
    parser.add_argument('--output_name', default='neuropal_app_predictions.csv')
    parser.add_argument('--device', default='cpu')
    parser.add_argument('--batch_size', type=int, default=32)
    parser.add_argument('--min_neighbors', type=int, default=2)
    parser.add_argument('--mc_samples', type=int, default=20)
    parser.add_argument('--confidence_threshold', type=float, default=0.5)
    parser.add_argument('--uncertainty_threshold', type=float, default=0.05)
    parser.add_argument('--quality_threshold', type=float, default=0.3)
    args = parser.parse_args()

    if args.volume_npy or args.volume_mat:
        if not args.output_npy or args.output_npy.suffix != '.npy':
            parser.error('Histogram matching requires --output-npy ending in .npy')
        if args.volume_npy:
            if args.output_npy.resolve() == args.volume_npy.resolve():
                parser.error('Choose an output file different from the raw input.')
            volume = np.load(args.volume_npy, mmap_mode='r', allow_pickle=False)
        else:
            header = {name: shape for name, shape, _ in whosmat(args.volume_mat)}
            if 'volume' not in header:
                raise ValueError('The MATLAB file must contain a variable named volume.')
            validate_volume_shape(header['volume'])
            volume = loadmat(args.volume_mat, variable_names=('volume',))['volume']
        data, _ = preprocess_volume(volume, args.dataset_id)
        np.save(args.output_npy, data[:volume.shape[-1]].transpose(2, 3, 1, 0), allow_pickle=False)
        return

    if not args.checkpoint_path:
        parser.error('--request_mat requires --checkpoint_path')
    if Path(args.output_name).name != args.output_name or not args.output_name.endswith('.csv'):
        parser.error('--output_name must be a CSV filename')
    if args.batch_size < 1 or args.min_neighbors < 0 or args.mc_samples < 1:
        parser.error('Batch size and MC samples must be positive and minimum neighbors nonnegative.')
    progress('Loading the three-scale GAT checkpoint')
    predictor, run_dir, _, training = build_model_and_predictor(args)
    volume, centers, spacing = load_app_request(args.request_mat)
    sample = make_sample(volume, centers, spacing, args.dataset_id)
    del volume
    progress(f'Predicting identities for {sample.n_neurons} centers')
    rows = predict_sample(predictor, sample, training, args)
    columns = ['neuron_idx', 'predicted_class', 'confidence', 'top5_classes', 'top5_probs', 'uncertainty', 'reason']
    with (run_dir / args.output_name).open('w', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, KeyError, NotImplementedError) as error:
        sys.exit(f'GAT input or model error: {error}')
