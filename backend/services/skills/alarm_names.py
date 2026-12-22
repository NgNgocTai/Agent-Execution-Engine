"""Names for alarm codes and devices: helpful, but never worth losing the counts for."""

from services.connectors import ConnectorUnavailable

INVENTORY_DOWN_NOTE = (
    "Nguồn inventory không truy cập được nên chỉ có mã, không có tên thiết bị/lỗi/trạm. "
    "Số lượng alarm vẫn đầy đủ."
)


def shares(counts, total):
    """Percentages computed here, so an answer never has to do arithmetic of its own."""
    return {key: round(100 * count / total, 1) for key, count in counts.items()} if total else {}


async def lookup(find, keys):
    """({key: record}, available). Stops at the first outage instead of waiting per key."""
    found = {}
    for key in keys:
        try:
            record = await find(key)
        except ConnectorUnavailable:
            return found, False
        if record:
            found[key] = record
    return found, True
