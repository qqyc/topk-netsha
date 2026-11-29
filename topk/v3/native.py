"""Reuse the v2 native selector while also accepting pre-packed partitions."""
from topk.native import NativeRecord, Selector, _unpack


class PreparedSelector(Selector):
    def select_prepared(self, data, k):
        output = (NativeRecord * min(len(data), k))()
        self._run(data, output, "heap")
        return _unpack(output)
