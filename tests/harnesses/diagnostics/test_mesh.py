from ple_arena.harnesses.diagnostics.ple_diag.mesh import check_mesh_data

_LIMITS = {"max_aspect": 3, "max_skew": 0.5, "target_size": 1, "size_tol": 0.05}


def test_square_passes_aspect_skew_and_size() -> None:
    report = check_mesh_data(
        {
            "elements": [{"id": "q", "nodes": [[0, 0], [1, 0], [1, 1], [0, 1]]}],
            "limits": _LIMITS,
        }
    )
    assert report.ok is True
    assert [item.name for item in report.findings] == ["aspect:q", "skew:q", "size:q"]


def test_skewed_quad_fails() -> None:
    # Bottom and top edges are length 1. The sides are short and the corner
    # angles are about 27 and 153 degrees, so skew is about 0.70.
    report = check_mesh_data(
        {
            "elements": [{"id": "bad", "nodes": [[0, 0], [1, 0], [1.2, 0.1], [0.2, 0.1]]}],
            "limits": {"max_aspect": 10, "max_skew": 0.5},
        }
    )
    assert report.ok is False
    skew = next(item for item in report.findings if item.name == "skew:bad")
    assert skew.ok is False


def test_right_triangle_within_a_loose_skew_limit() -> None:
    # Angles are 90, 45 and 45. Ideal is 60, so skew is 0.5.
    report = check_mesh_data(
        {
            "elements": [{"id": "t", "nodes": [[0, 0], [1, 0], [0, 1]]}],
            "limits": {"max_aspect": 2, "max_skew": 0.5},
        }
    )
    assert report.ok is True
