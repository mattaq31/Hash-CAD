"""Generate the paper's 64-handle square, export a Hash-CAD workbook, and verify it with eqcorr2d."""

from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import numpy as np

from crisscross.core_functions.megastructures import Megastructure
from crisscross.core_functions.slat_design import generate_standard_square_slats
from eqcorr2d.eqcorr2d_interface import wrap_eqcorr2d


# Each slat has 32 binding sites. With 32 horizontal and 32 vertical slats, the square has 1,024 crossings.
SLAT_LENGTH = 32

# Used only to verify the finished grid against Figure 5. Equation 1 generates every handle ID independently.
# To reproduce this checksum, read the printed IDs (0-63) row by row, skipping the border labels. Hash the
# resulting 1,024 bytes with sha256(bytes(printed_ids)).hexdigest().
FIGURE_5_SHA256 = "c4a1c9ef23db9c4d697e38d5c098ca81612f2c1b8f06c4608f64fd5c38eafd94"
# Section 7 gives (placements, maximum matches, two-match placements) for each comparison.
PAPER_BENCHMARKS = {
    ("row vs column", 0): (64512, 1, 0),
    ("row vs column", 180): (64512, 1, 0),
    ("within family", 0): (66464, 1, 0),
    ("within family", 180): (66528, 2, 7906),
}


def generate_handle_grid():
    """Return the assembly handle array indexed by [row, column, interface] for the two-layer square."""
    # The paper represents a GF(64) key with six bits. Multiplication by x shifts those bits left.
    # If x^6 spills out, the field rule x^6 = x + 1 folds it back in by toggling the two lowest bits.
    keys = [1]
    for _ in range(63):
        previous = keys[-1]
        shifted = (previous << 1) & 0b111111
        if previous & 0b100000:
            shifted ^= 0b11
        keys.append(shifted)

    # The columns take the first 32 keys. The rows take the next 32, ending at 1 as the cycle repeats.
    column_keys = np.array(keys[:SLAT_LENGTH], dtype=np.uint8)
    row_keys = np.array(keys[SLAT_LENGTH:], dtype=np.uint8)
    # The outer operation applies row_key XOR column_key at every crossing (equation 1).
    # For example, row 1 has key 18 and column 2 has key 4, giving paper ID 22 and Hash-CAD ID 23.
    paper_grid = np.bitwise_xor.outer(row_keys, column_keys)
    # All IDs are assigned at this point. Stop before relabeling, scoring, or export if any cell differs from Figure 5.
    if sha256(paper_grid.tobytes()).hexdigest() != FIGURE_5_SHA256:
        raise ValueError("The generated handle IDs or their row/column order differ from Figure 5.")
    # Hash-CAD reserves zero for an empty site. Add one after XOR, then add the single interface axis.
    return (paper_grid + 1)[..., None]


def verify_paper_counts(megastructure):
    """Compare the engine's per-orientation counts to the four placement benchmarks in section 7."""
    # Each dictionary maps a slat ID to its 32 assembly IDs in site order. Rows carry handles, columns antihandles.
    handle_dict, antihandle_dict = megastructure.get_bag_of_slat_handles()
    # Classic mode slides each pair through all 63 overlapping offsets at 0 and 180 degrees.
    # report_full exposes each rotation separately. Its histogram bin m counts placements with m equal nonzero IDs.
    cross = wrap_eqcorr2d(handle_dict, antihandle_dict, mode="classic", report_full=True)
    histograms = {("row vs column", angle): result["hist"] for angle, result in cross["rotations"].items()}
    for family in (handle_dict, antihandle_dict):
        result = wrap_eqcorr2d(family, family, mode="classic", report_full=True, local_histogram=True)
        # The engine computes ordered pairs. The paper counts each pair once, including the diagonal.
        pairs = np.triu_indices(len(family))
        for angle, rotation in result["rotations"].items():
            # local_hist[i, j, m] counts m-match placements of slats i and j. Sum the selected upper-triangle pairs.
            hist = rotation["local_hist"][pairs].sum(axis=0, dtype=np.int64)
            if angle == 0:
                # Omit only each slat's exactly registered forward self-placement. Keep its other shifts.
                hist[SLAT_LENGTH] -= len(family)
            key = ("within family", angle)
            histograms[key] = histograms.get(key, 0) + hist

    for key, expected in PAPER_BENCHMARKS.items():
        histogram = histograms[key]
        # Section 7 reports all placements, the largest occupied match bin, and the number of two-match placements.
        actual = (int(histogram.sum()), int(np.flatnonzero(histogram)[-1]), int(histogram[2]))
        if actual != expected:
            raise ValueError(f"{key}: expected {expected}, got {actual}")
        print(f"{key[0]}, {key[1]:3} degrees: {actual[0]:,} placements, max {actual[1]}, two matches {actual[2]:,}")


def generate_square(output_path):
    """Score the square and publish the workbook after checking its saved geometry, handles, and scores."""
    slat_array, _ = generate_standard_square_slats(SLAT_LENGTH)
    handle_array = generate_handle_grid()
    megastructure = Megastructure(slat_array=slat_array)
    # The desktop importer reads metadata!A8:A9 as "Layer <ID>" and strips the prefix to build its slat keys.
    for layer, layer_id in enumerate(("Layer A", "Layer B"), start=1):
        megastructure.layer_palette[layer]["ID"] = layer_id
    megastructure.hashcad_canvas_metadata["canvas_offset_max"] = (SLAT_LENGTH - 1, SLAT_LENGTH - 1)
    # One interface value assigns both the handle and its complementary antihandle at the crossing.
    megastructure.assign_assembly_handles(handle_array)
    # get_parasitic_interactions delegates to eqcorr2d. The cross-family maximum gives L.
    # The same-family maximum counts contacts in a wrong placement, so one more contact gives U.
    valency_results = megastructure.get_parasitic_interactions()
    np.testing.assert_equal((valency_results["worst_match_score"], valency_results["similarity_score"]), (1, 2))
    verify_paper_counts(megastructure)

    # A file moved out of a private temp directory can retain that directory's restrictive ACL on Windows.
    workbook = output_path.with_name(f"{output_path.stem}_{uuid4().hex[:12]}{output_path.suffix}")
    workbook.touch(exist_ok=False)
    try:
        megastructure.export_design(workbook.name, workbook.parent)
        restored = Megastructure(import_design_file=workbook)
        # Python also accepts bare IDs, so explicitly check the desktop format after reading the saved workbook.
        np.testing.assert_equal([restored.layer_palette[i]["ID"] for i in (1, 2)], ["Layer A", "Layer B"])
        # The occupancy grid records which slat covers each site. Check site order separately to catch reversals.
        np.testing.assert_array_equal(restored.generate_assembly_handle_grid(), handle_array)
        np.testing.assert_array_equal(restored.generate_slat_occupancy_grid(), slat_array)
        for key, original in megastructure.slats.items():
            if original.slat_position_to_coordinate != restored.slats[key].slat_position_to_coordinate:
                raise ValueError(f"Excel round trip changed the site order of {key}.")
        np.testing.assert_equal(restored.get_parasitic_interactions(), valency_results)
    except BaseException:
        workbook.unlink(missing_ok=True)
        raise

    try:
        workbook.replace(output_path)
    except PermissionError:
        print(f"Could not replace {output_path.name}. Keeping the verified copy as {workbook.name}.")
        output_path = workbook

    # The sidebar displays the two bond counts. The Python evolver also reports the Duplication Risk Score.
    # For the effective count, Hash-CAD sums Boltzmann weights over placements, averages over pairs, then takes a log.
    print(f"Max Bond Count (worst_match_score): {valency_results['worst_match_score']}")
    print(f"Eff. Bond Count (mean_log_score): {valency_results['mean_log_score']:.9f}")
    print(f"Duplication Risk Score (similarity_score): {valency_results['similarity_score']}")
    print(f"Verified workbook: {output_path}")
    return output_path


if __name__ == "__main__":
    generate_square(Path(__file__).with_name("crisscross_square_64.xlsx"))
