"""Photometric helpers for raw-camera measurements and synthetic controls."""

import cv2
import numpy as np


def linear_srgb(values):
    x = np.asarray(values, dtype=np.float32) / 255
    return np.where(x <= .04045, x / 12.92, ((x + .055) / 1.055) ** 2.4)


def encoded_srgb(values):
    x = np.clip(values, 0, 1)
    return np.rint(255 * np.where(x <= .0031308, 12.92 * x, 1.055 * x ** (1 / 2.4) - .055)).astype(np.uint8)


def edge_psf(gray):
    """Estimate Gaussian sigma from normalized gradient profiles at strong edges."""
    image = np.asarray(gray, dtype=np.float32)
    if min(image.shape) < 12:
        return .8
    dx = cv2.Sobel(image, cv2.CV_32F, 1, 0, ksize=3, scale=.125)
    dy = cv2.Sobel(image, cv2.CV_32F, 0, 1, ksize=3, scale=.125)
    magnitude = np.hypot(dx, dy)
    core = magnitude[4:-4, 4:-4]
    peaks = (core == cv2.dilate(core, np.ones((3, 3), np.uint8))) & (core > np.quantile(core, .96))
    row, col = np.nonzero(peaks)
    if not len(row):
        return .8
    row, col = row[::max(1, len(row) // 80)] + 4, col[::max(1, len(col) // 80)] + 4
    vx, vy = dx[row, col] / magnitude[row, col], dy[row, col] / magnitude[row, col]
    offsets = np.arange(-3, 4, dtype=np.float32)
    cross_x = (col[:, None] + vx[:, None] * offsets).astype(np.float32)
    cross_y = (row[:, None] + vy[:, None] * offsets).astype(np.float32)
    profiles = cv2.remap(magnitude, cross_x, cross_y, cv2.INTER_LINEAR)
    profiles = np.maximum(profiles - .5 * (profiles[:, :1] + profiles[:, -1:]), 0)
    weight = profiles.sum(axis=1)
    usable = weight > 1e-8
    if not usable.any():
        return .8
    variance = (profiles[usable] @ offsets ** 2) / weight[usable]
    return float(np.clip(np.sqrt(np.median(variance)), .45, 2.5))


def delta_e_00(first, second):
    """CIEDE2000, with unit parametric weights for the viewed surface."""
    l1, a1, b1 = np.moveaxis(np.asarray(first), -1, 0)
    l2, a2, b2 = np.moveaxis(np.asarray(second), -1, 0)
    c = (np.hypot(a1, b1) + np.hypot(a2, b2)) / 2
    g = .5 * (1 - np.sqrt(c ** 7 / (c ** 7 + 25. ** 7)))
    a1, a2 = a1 * (1 + g), a2 * (1 + g)
    c1, c2 = np.hypot(a1, b1), np.hypot(a2, b2)
    h1, h2 = np.rad2deg(np.arctan2(b1, a1)) % 360, np.rad2deg(np.arctan2(b2, a2)) % 360
    chromatic = (c1 * c2) > 0
    diff = h2 - h1
    dh = np.where(chromatic, (diff + 180) % 360 - 180, 0)
    hue = 2 * np.sqrt(c1 * c2) * np.sin(np.deg2rad(dh / 2))
    mean_h = (h1 + h2) / 2
    mean_h = np.where(chromatic & (abs(diff) > 180), (mean_h + 180) % 360, mean_h)
    mean_h = np.where(chromatic, mean_h, h1 + h2)
    t = (1 - .17 * np.cos(np.deg2rad(mean_h - 30)) + .24 * np.cos(np.deg2rad(2 * mean_h))
         + .32 * np.cos(np.deg2rad(3 * mean_h + 6)) - .20 * np.cos(np.deg2rad(4 * mean_h - 63)))
    light = ((l1 + l2) / 2 - 50) ** 2
    mean_c = (c1 + c2) / 2
    light_term = (l2 - l1) / (1 + .015 * light / np.sqrt(20 + light))
    chroma_term = (c2 - c1) / (1 + .045 * mean_c)
    hue_term = hue / (1 + .015 * mean_c * t)
    rt = -2 * np.sqrt(mean_c ** 7 / (mean_c ** 7 + 25. ** 7)) * np.sin(
        np.deg2rad(60 * np.exp(-((mean_h - 275) / 25) ** 2)))
    return np.sqrt(np.maximum(0, light_term ** 2 + chroma_term ** 2 + hue_term ** 2 + rt * chroma_term * hue_term))
