from src.workflow import reconcile_queue, resolve_page


def test_queue_preserves_order_and_removes_only_unavailable():
    assert reconcile_queue(["B", "A", "B", "C"], {"A", "B", "D"}) == ["B", "A"]


def test_queue_survives_empty_search_when_base_has_pending_companies():
    assert reconcile_queue(["A", "B"], {"A", "B", "C"}) == ["A", "B"]
    assert reconcile_queue(["A", "B"], {"B", "C"}) == ["B"]


def test_page_kept_after_confirmation_and_clamped_when_last_page_disappears():
    assert resolve_page(3, ("filter", 20), ("filter", 20), 4) == 3
    assert resolve_page(3, ("filter", 20), ("filter", 20), 2) == 2
    assert resolve_page(3, ("filter", 20), ("filter", 20), 0) == 1


def test_filter_or_page_size_change_resets_navigation():
    assert resolve_page(3, ("old", 20), ("new", 20), 4) == 1
    assert resolve_page(3, ("filter", 20), ("filter", 50), 4) == 1
