"""Shared response maps and proposal records for the patch evidence viewer."""

from dataclasses import dataclass, field
import gzip
import json
import struct

import numpy as np


@dataclass
class Evidence:
    response: np.ndarray
    coverage: np.ndarray
    labels: np.ndarray
    proposals: list = field(default_factory=list)
    fields: dict = field(default_factory=dict)

    def crop_rgb(self, region, size, photo):
        def crop(array, fill):
            cut = array[region]
            result = np.full((size, size), fill, dtype=array.dtype)
            result[:cut.shape[0], :cut.shape[1]] = cut
            result[~photo] = fill
            return result

        labels = crop(self.labels, 0)
        used = np.unique(labels)
        used = used[used != 0]
        renumber = np.zeros(len(self.proposals) + 1, dtype=np.int32)
        renumber[used] = np.arange(1, len(used) + 1)
        return Evidence(crop(self.response, np.nan), crop(self.coverage, 0), renumber[labels],
                        [self.proposals[i - 1] for i in used],
                        {name: crop(values, np.nan) for name, values in self.fields.items()})


def pack_evidence(maps, notes=()):
    """Length-prefixed JSON (padded to 4 bytes), then row-major float32 bands."""
    directory = {}
    blocks = []
    for name, result in maps.items():
        bands = {"response": result.response, "coverage": result.coverage,
                 "labels": result.labels, **result.fields}
        directory[name] = {"bands": list(bands), "proposals": result.proposals}
        blocks.extend(np.asarray(values, dtype="<f4").tobytes() for values in bands.values())
    header = json.dumps({"maps": directory, "notes": list(notes)}, allow_nan=False).encode()
    header += b" " * (-len(header) % 4)
    return gzip.compress(b"".join((struct.pack("<I", len(header)), header, *blocks)), compresslevel=1)
