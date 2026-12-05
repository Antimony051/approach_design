"""Fit and verify the rigid LiDAR-to-camera transform for a C1 fixture session."""

import argparse
import csv
from dataclasses import dataclass
import json
from pathlib import Path

import cv2
import numpy as np
from scipy.optimize import least_squares
from scipy.sparse import lil_matrix
from scipy.spatial.transform import Rotation


SURFACES = ("falling_ramp", "rising_ramp", "reference_strip")
FOOTPRINTS = ("falling_C", "rising_B", "reference_strip")
TRANSFORM_SCALE = np.array([0.1, 0.1, 0.1, 80, 80, 80])


@dataclass
class Geometry:
    tag_points: np.ndarray
    tag7_center: np.ndarray
    slopes: np.ndarray
    intercepts: np.ndarray
    bounds: np.ndarray


@dataclass
class Observation:
    path: Path
    image_points: np.ndarray
    first_image: Path
    lidar_groups: list


@dataclass
class CameraPose:
    rotation: np.ndarray
    translation: np.ndarray
    rms_px: float


def read_json(path):
    return json.loads(path.read_text())


def read_geometry(session):
    data = read_json(session / "fixture_geometry.json")["operator_reported_geometry_mm"]
    tags = data["tags"]
    width, height = np.array(tags["black_square_size_xy"]) / 2
    heights = data["reported_heights"]
    centers = [tags["centers_xy"][str(tag)] + [heights["tag_platform_top"]] for tag in (6, 7)]
    # The decoded corner order is lower fixture X and Y, then +X, +X/+Y, +Y.
    offsets = np.array([[-width, -height, 0], [width, -height, 0],
                        [width, height, 0], [-width, height, 0]])
    tag_points = np.concatenate([np.asarray(center) + offsets for center in centers])
    bounds = np.asarray([[data["planar_footprints"][key][axis] for axis in ("x", "y")]
                         for key in FOOTPRINTS], dtype=float)
    start_height = np.asarray([heights["ramp_high_end"], heights["ramp_low_end"], 0.0])
    end_height = np.asarray([heights["ramp_low_end"], heights["ramp_high_end"], 0.0])
    slopes = (end_height - start_height) / np.diff(bounds[:, 1, :], axis=1).ravel()
    return Geometry(tag_points, np.asarray(centers[1]), slopes,
                    start_height - slopes * bounds[:, 1, 0], bounds)


def load_observation(session, info):
    folder = session / info["path"]
    frames = read_json(folder / "tag_detections.json")
    tagged = [frame for frame in frames if {tag["id"] for tag in frame["tags"]} == {6, 7}]
    if not tagged:
        raise ValueError(f"No two-tag frames in {folder}")
    image_points = np.median([
        np.concatenate([tag["corners_xy_px"] for tag in sorted(frame["tags"], key=lambda t: t["id"])])
        for frame in tagged
    ], axis=0)
    review = read_json(folder / "quality_report.json")
    with (folder / "lidar_summary.csv").open(newline="") as stream:
        median_points = np.asarray([
            [float(row["first_echo_cross_mm"]), 0, float(row["first_echo_down_mm"])]
            for row in csv.DictReader(stream)
            if row["echo"] == "1" and row["first_echo_cross_mm"] and
            int(row["valid_count"]) >= 0.8 * info["complete_lidar_sweeps"]
        ])
    groups = []
    for surface, label in enumerate(SURFACES):
        region = review.get("illustrative_planar_regions", {}).get(label)
        if region is None:
            continue
        lower, upper = region["lidar_cross_window_mm"]
        points = median_points[(median_points[:, 0] >= lower) & (median_points[:, 0] <= upper)]
        if len(points) < 2:
            raise ValueError(f"Insufficient first returns for {label} in {folder}")
        # The samples are closer together than the laser footprint. Use medians
        # over sections approximately 8 mm wide and retain every beam for review.
        section_count = min(len(points), max(1, int(np.ceil((upper - lower) / 8))))
        sections = np.asarray([np.median(section, axis=0) for section in np.array_split(points, section_count)])
        groups.append((surface, sections, points))
    return Observation(folder, image_points, folder / tagged[0]["image"], groups)


def pixel_residual(tag_points, image_points, rotation, translation, camera_matrix, distortion):
    projection = cv2.projectPoints(tag_points, rotation, translation, camera_matrix, distortion)[0]
    return projection.reshape(-1, 2) - image_points


def camera_pose(geometry, tag_points, observation, camera_matrix, distortion):
    # Use both planar pose starts even after estimating a small tag-placement
    # correction. Choose using image reprojection alone, including on E02.
    available, rotations, translations, _ = cv2.solvePnPGeneric(
        geometry.tag_points, observation.image_points, camera_matrix, distortion,
        flags=cv2.SOLVEPNP_IPPE
    )
    if not available:
        raise ValueError(f"Pose estimation failed for {observation.path}")
    candidates = []
    for rotation, translation in zip(rotations, translations):
        solved, rotation, translation = cv2.solvePnP(
            tag_points, observation.image_points, camera_matrix, distortion, rotation, translation,
            useExtrinsicGuess=True, flags=cv2.SOLVEPNP_ITERATIVE
        )
        matrix = cv2.Rodrigues(rotation)[0]
        if solved and np.all((tag_points @ matrix.T + translation.ravel())[:, 2] > 0):
            errors = pixel_residual(tag_points, observation.image_points, rotation, translation,
                                    camera_matrix, distortion)
            candidates.append(CameraPose(matrix, translation.ravel(), float(np.sqrt(np.mean(np.sum(errors**2, axis=1))))))
    if not candidates:
        raise ValueError(f"No forward-facing camera pose for {observation.path}")
    return min(candidates, key=lambda candidate: candidate.rms_px)


def adjusted_tag_points(geometry, adjustment):
    points = geometry.tag_points.copy()
    rotation = Rotation.from_rotvec(adjustment[:3]).as_matrix()
    points[4:] = (points[4:] - geometry.tag7_center) @ rotation.T + geometry.tag7_center + adjustment[3:]
    return points


def fit_tag_placement(geometry, observations, train_ids, camera_matrix, distortion, nominal_poses):
    initial = np.concatenate([np.zeros(6), *[
        np.r_[Rotation.from_matrix(nominal_poses[pose].rotation).as_rotvec(), nominal_poses[pose].translation]
        for pose in train_ids
    ]])
    pattern = lil_matrix((16 * len(train_ids), len(initial)), dtype=int)
    for index in range(len(train_ids)):
        pattern[16*index:16*(index+1), :6] = 1
        pattern[16*index:16*(index+1), 6+6*index:12+6*index] = 1

    def objective(params):
        model = adjusted_tag_points(geometry, params[:6])
        return np.concatenate([
            pixel_residual(model, observations[pose].image_points, camera[:3], camera[3:],
                           camera_matrix, distortion).ravel()
            for pose, camera in zip(train_ids, params[6:].reshape(-1, 6))
        ])

    fitted = least_squares(objective, initial, jac_sparsity=pattern.tocsr(), loss="soft_l1",
                           f_scale=1.0, x_scale=[0.05]*3 + [3]*3 + ([0.1]*3 + [50]*3)*len(train_ids),
                           max_nfev=300, ftol=1e-9, gtol=1e-8, xtol=1e-9)
    return fitted.x[:6], {"converged": bool(fitted.success), "function_evaluations": fitted.nfev}


def target_groups(params, geometry, observations, camera_poses, pose_ids, every_beam=False, range_bias_mm=0.0):
    rotation = Rotation.from_rotvec(params[:3]).as_matrix()
    translation = params[3:6]
    height = geometry.intercepts.copy()
    if len(params) == 7:
        height[2] = params[6]
    for pose in pose_ids:
        camera = camera_poses[pose]
        for surface, sections, beams in observations[pose].lidar_groups:
            lidar = beams if every_beam else sections
            if range_bias_mm:
                lidar = lidar + range_bias_mm * lidar / np.linalg.norm(lidar, axis=1, keepdims=True)
            in_camera = lidar @ rotation.T + translation
            in_fixture = (in_camera - camera.translation) @ camera.rotation
            slope = geometry.slopes[surface]
            residual = (in_fixture[:, 2] - height[surface] - slope * in_fixture[:, 1]) / np.hypot(1, slope)
            lower = geometry.bounds[surface, :, 0]
            upper = geometry.bounds[surface, :, 1]
            xy = in_fixture[:, :2]
            outside_mm = np.maximum(np.maximum(lower - xy, xy - upper), 0.0)
            yield pose, surface, lidar, in_camera, in_fixture, residual, outside_mm


def fit_extrinsic(geometry, observations, camera_poses, train_ids, fit_gap=True, range_bias_mm=0.0):
    initial = np.array([0.0, 0.0, 0.0, 0.0, 80.0, -95.0] + ([4.0] if fit_gap else []))
    scales = np.r_[TRANSFORM_SCALE, 10.0] if fit_gap else TRANSFORM_SCALE

    def objective(params):
        terms = []
        for *_, residual, outside in target_groups(params, geometry, observations, camera_poses, train_ids,
                                                   range_bias_mm=range_bias_mm):
            weight = np.sqrt(len(residual))
            terms.append(residual / weight)
            # The fixture faces have finite footprints. Use a weak penalty
            # outside their reported dimensions, with 5 mm of edge tolerance.
            terms.append(0.2 * np.maximum(outside - 5.0, 0.0).ravel() / weight)
        return np.concatenate(terms)

    fit = least_squares(objective, initial, loss="soft_l1", f_scale=1.5, x_scale=scales, max_nfev=350)
    singular_values = np.linalg.svd(fit.jac * scales, compute_uv=False)
    status = {"converged": bool(fit.success), "scaled_jacobian_rank": int(np.linalg.matrix_rank(fit.jac*scales)),
              "scaled_jacobian_condition_number": float(singular_values[0]/singular_values[-1])}
    return fit.x, status


def error_stats(errors):
    return {"count": int(len(errors)), "rms_mm": float(np.sqrt(np.mean(errors**2))),
            "mean_signed_mm": float(np.mean(errors)), "p95_absolute_mm": float(np.percentile(np.abs(errors), 95)),
            "max_absolute_mm": float(np.max(np.abs(errors)))}


def evaluate(params, geometry, observations, camera_poses, pose_ids):
    grouped = list(target_groups(params, geometry, observations, camera_poses, pose_ids, every_beam=True))
    regions = []
    for pose, surface, lidar, _, fixture, errors, outside in grouped:
        regions.append({"pose": pose, "surface": SURFACES[surface], **error_stats(errors),
                        "lidar_cross_window_mm": [float(lidar[:, 0].min()), float(lidar[:, 0].max())],
                        "median_fixture_xyz_mm": np.median(fixture, axis=0).tolist(),
                        "maximum_outside_reported_surface_mm": float(np.max(outside))})
    by_pose = {}
    for pose in pose_ids:
        errors = np.concatenate([group[-2] for group in grouped if group[0] == pose])
        by_pose[pose] = {**error_stats(errors), "tag_reprojection_rms_px": camera_poses[pose].rms_px}
    return {"overall": error_stats(np.concatenate([group[-2] for group in grouped])),
            "by_pose": by_pose, "by_surface": regions}


def transform_dict(params):
    rotation = Rotation.from_rotvec(params[:3])
    matrix = np.eye(4)
    matrix[:3, :3] = rotation.as_matrix()
    matrix[:3, 3] = params[3:6]/1000
    inverse = np.linalg.inv(matrix)
    assert np.allclose(matrix @ inverse, np.eye(4))
    assert np.isclose(np.linalg.det(matrix[:3, :3]), 1)
    return {
        "T_camera_from_lidar_4x4_m": matrix.tolist(),
        "T_lidar_from_camera_4x4_m": inverse.tolist(),
        "translation_camera_xyz_mm": params[3:6].tolist(),
        "rotation_fixed_xyz_deg": rotation.as_euler("xyz", degrees=True).tolist(),
        "rotation_quaternion_xyzw": rotation.as_quat().tolist(),
        "estimated_gap_height_in_reported_height_datum_mm": float(params[6]) if len(params) == 7 else 0.0,
    }


def delta(reference, variant):
    relative = Rotation.from_rotvec(reference[:3]).inv() * Rotation.from_rotvec(variant[:3])
    return {
        "translation_delta_camera_mm": (variant[3:6] - reference[3:6]).tolist(),
        "translation_delta_norm_mm": float(np.linalg.norm(variant[3:6]-reference[3:6])),
        "relative_rotation_deg": float(np.degrees(relative.magnitude())),
    }


def plot_validation(out, params, geometry, observations, camera_poses, pose_id, camera_matrix, distortion):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from PIL import Image

    fig, (image, residual) = plt.subplots(1, 2, figsize=(13, 5.8), layout="constrained",
                                          gridspec_kw={"width_ratios": [1.45, 1.0]})
    with Image.open(observations[pose_id].first_image) as picture:
        image.imshow(picture)
        width, height = picture.size
    visible_points = [observations[pose_id].image_points]
    colors = ("#ea8032", "#26a5c9", "#66c96c")
    for _, surface, lidar, points, _, errors, _ in target_groups(
            params, geometry, observations, camera_poses, [pose_id], every_beam=True):
        uv = cv2.projectPoints(points, np.zeros(3), np.zeros(3), camera_matrix, distortion)[0].reshape(-1, 2)
        visible_points.append(uv)
        label = SURFACES[surface].replace("_", " ").capitalize()
        image.scatter(*uv.T, color=colors[surface], s=11, linewidths=0, label=label)
        residual.scatter(lidar[:, 0], errors, s=14, color=colors[surface], label=label)
    image.set_title(f"{pose_id} LiDAR points projected into camera")
    margin = 110
    projected = np.concatenate(visible_points)
    lower = np.maximum(projected.min(axis=0) - margin, (0, 0))
    upper = np.minimum(projected.max(axis=0) + margin, (width, height))
    image.set_xlim(lower[0], upper[0])
    image.set_ylim(upper[1], lower[1])
    image.set_xlabel("Image column (px)")
    image.set_ylabel("Image row (px)")
    residual.axhline(0, color="#343c45", linewidth=1)
    residual.set_xlabel("LiDAR cross-track (mm)")
    residual.set_ylabel("Signed point-to-plane error (mm)")
    residual.set_title("Held-out surface residuals")
    residual.legend(loc="best", fontsize=8)
    residual.grid(alpha=0.24)
    fig.savefig(out, dpi=180)
    plt.close(fig)


def fit_with_intrinsics(geometry, observations, train, intrinsics):
    matrix = np.asarray(intrinsics["camera_matrix_px"])
    distortion = np.asarray(intrinsics["distortion_k1_k2_p1_p2_k3"])
    nominal = {pose: camera_pose(geometry, geometry.tag_points, observation, matrix, distortion)
               for pose, observation in observations.items()}
    adjustment, status = fit_tag_placement(geometry, observations, train, matrix, distortion, nominal)
    tag_points = adjusted_tag_points(geometry, adjustment)
    poses = {pose: camera_pose(geometry, tag_points, observation, matrix, distortion)
             for pose, observation in observations.items()}
    return matrix, distortion, nominal, adjustment, status, poses


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session", type=Path, help="C1 calibration session directory")
    parser.add_argument("--out", type=Path, help="Output directory, defaulting to SESSION/extrinsic_calibration")
    args = parser.parse_args()
    session = args.session
    out = args.out or session / "extrinsic_calibration"
    out.mkdir(parents=True, exist_ok=True)
    summary = read_json(session / "session_summary.json")
    train, validation = summary["optimization_poses"], summary["independent_validation_poses"]
    assert set(train).isdisjoint(validation)
    geometry = read_geometry(session)
    intrinsic_file = "intrinsic_calibration/intrinsics_sufficiency_check.json"
    intrinsics = read_json(session / intrinsic_file)
    observations = {info["pose"]: load_observation(session, info) for info in summary["pose_details"]}
    matrix, distortion, nominal, adjustment, tag_status, poses = fit_with_intrinsics(
        geometry, observations, train, intrinsics["mixed_fit"]
    )
    params, status = fit_extrinsic(geometry, observations, poses, train)
    fitting = evaluate(params, geometry, observations, poses, train)
    held_out = evaluate(params, geometry, observations, poses, validation)
    _, _, _, _, _, alternate_poses = fit_with_intrinsics(
        geometry, observations, train, intrinsics["held_still_fit"]
    )
    variants = {
        "nominal_tags_nominal_gap": fit_extrinsic(geometry, observations, nominal, train, fit_gap=False)[0],
        "adjusted_tags_nominal_gap": fit_extrinsic(geometry, observations, poses, train, fit_gap=False)[0],
        "alternate_camera_intrinsics": fit_extrinsic(geometry, observations, alternate_poses, train)[0],
    }
    sensitivity = {}
    for label, value in variants.items():
        camera = alternate_poses if label == "alternate_camera_intrinsics" else nominal if label == "nominal_tags_nominal_gap" else poses
        sensitivity[label] = {**delta(params, value),
                              "T_camera_from_lidar_4x4_m": transform_dict(value)["T_camera_from_lidar_4x4_m"],
                              "held_out_rms_mm": evaluate(value, geometry, observations, camera, validation)["overall"]["rms_mm"]}
    for bias in (-5.0, 5.0):
        variant, _ = fit_extrinsic(geometry, observations, poses, train, range_bias_mm=bias)
        sensitivity[f"range_bias_{bias:+.0f}_mm"] = delta(params, variant)
    ablations = {}
    for omitted in train:
        kept = [pose for pose in train if pose != omitted]
        variant, _ = fit_extrinsic(geometry, observations, poses, kept)
        ablations[omitted] = {**delta(params, variant), "omitted_pose_rms_mm": evaluate(
            variant, geometry, observations, poses, [omitted])["overall"]["rms_mm"]}

    report = {
        "status": "provisional bench calibration",
        "convention": "For homogeneous column vectors in metres, p_camera = T_camera_from_lidar_4x4_m @ p_lidar.",
        "lidar_frame": {
            "x": "cross-track, range*sin(scan angle)",
            "y": "perpendicular to the scan plane, z cross x",
            "z": "scanner forward along the zero-angle beam, range*cos(scan angle), down on the level rig",
        },
        "camera_frame": {"x": "right in image", "y": "down in image", "z": "forward through lens"},
        "camera_intrinsics": {"source": intrinsic_file, "field": "mixed_fit", "camera_matrix_px": matrix.tolist(),
                              "distortion_k1_k2_p1_p2_k3": distortion.tolist(),
                              "mode": "IMX219 full crop at 3280 × 2464, current manual focus"},
        **transform_dict(params),
        "training_pose_ids": train,
        "held_out_pose_ids": validation,
        "optimization": status,
        "tag7_estimated_adjustment": {
            "translation_fixture_xyz_mm": adjustment[3:].tolist(),
            "rotation_fixed_xyz_deg": Rotation.from_rotvec(adjustment[:3]).as_euler("xyz", degrees=True).tolist(),
            "fixed_tag_id": 6, "optimized_from_training_camera_images_only": True, **tag_status,
            "nominal_tag_reprojection_rms_px": float(np.sqrt(np.mean([nominal[pose].rms_px**2 for pose in train]))),
            "adjusted_tag_reprojection_rms_px": float(np.sqrt(np.mean([poses[pose].rms_px**2 for pose in train]))),
        },
        "training": fitting,
        "held_out": held_out,
        "sensitivity": sensitivity,
        "lidar_fit_leave_one_pose_out_with_tag_template_fixed": ablations,
        "assumptions": [
            "The reported ramp endpoints share a height datum with the reported tag-platform height. The reference strip height in that datum is estimated from the training poses.",
            "The tag 7 correction is an estimate relative to fixed tag 6 and the reported geometry.",
            "Samples come from reviewed surface interiors. The fit uses spaced group medians and the metrics use all accepted median first-return beams in those regions.",
            "The held-out camera pose uses its camera images and the training-derived tag template. Its LiDAR points are used for evaluation.",
            "Plane residuals describe this bench test. The horizontal and vertical lever arm sensitivity should be considered before using the model for operational-height measurements.",
        ],
    }
    (out / "transform.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
    for pose in validation:
        plot_validation(out / f"held_out_{pose}.png", params, geometry, observations, poses, pose, matrix, distortion)
    print(json.dumps({**transform_dict(params), "training": fitting["overall"], "held_out": held_out["overall"],
                      "optimization": status,
                      "largest_leave_one_pose_out_translation_change": max(
                          ablations, key=lambda pose: ablations[pose]["translation_delta_norm_mm"]),
                      "alternate_intrinsics_delta": sensitivity["alternate_camera_intrinsics"]}, indent=2))


if __name__ == "__main__":
    main()
