#include <algorithm>
#include <cstddef>
#include <cstdint>
#include <vector>

struct Record {
    std::int64_t score;
    std::uint32_t source;
    std::uint32_t id;
};

static_assert(sizeof(Record) == 16);

static bool better(const Record &a, const Record &b) {
    if (a.score != b.score) return a.score > b.score;
    if (a.source != b.source) return a.source < b.source;
    return a.id < b.id;
}

static void replace_if_better(const Record &next, Record *heap, std::size_t k) {
    if (!better(next, heap[0])) return;
    std::pop_heap(heap, heap + k, better);
    heap[k - 1] = next;
    std::push_heap(heap, heap + k, better);
}

static void select_heap(const Record *first, const Record *last,
                        std::size_t k, Record *result) {
    const Record *next = first + k;
    std::copy(first, next, result);
    std::make_heap(result, result + k, better);
    for (; next != last; ++next) replace_if_better(*next, result, k);
    std::sort_heap(result, result + k, better);
}

static void select_slots(const Record *first, const Record *last,
                         std::size_t k, Record *result) {
    std::size_t used = 0;
    for (const Record *next = first; next != last; ++next) {
        if (used == k && !better(*next, result[k - 1])) continue;
        if (used < k) ++used;
        std::size_t index = used - 1;
        while (index > 0 && better(*next, result[index - 1])) {
            result[index] = result[index - 1];
            --index;
        }
        result[index] = *next;
    }
}

// Input and output must be disjoint. The caller allocates min(n, k) records.
extern "C" int topk_select(const Record *input, std::size_t n, std::size_t k,
                           int method, Record *result) noexcept {
    if (method < 0 || method > 2) return -1;
    k = std::min(n, k);
    if (k == 0) return 0;
    try {
        switch (method) {
        case 0:
            select_heap(input, input + n, k, result);
            break;
        case 1:
            select_slots(input, input + n, k, result);
            break;
        case 2: {
            std::vector<Record> sorted(input, input + n);
            std::sort(sorted.begin(), sorted.end(), better);
            std::copy_n(sorted.begin(), k, result);
            break;
        }
        }
        return 0;
    } catch (...) {
        return -1;
    }
}

// The caller owns the heap, its logical size, and its capacity.
extern "C" std::size_t topk_offer(Record *heap, std::size_t used, std::size_t limit,
                                  const Record *input, std::size_t n) noexcept {
    if (limit == 0) return 0;
    for (std::size_t i = 0; i < n; ++i) {
        if (used < limit) {
            heap[used++] = input[i];
            std::push_heap(heap, heap + used, better);
        } else {
            replace_if_better(input[i], heap, limit);
        }
    }
    return used;
}

extern "C" void topk_snapshot(const Record *heap, std::size_t used,
                              Record *output) noexcept {
    if (used == 0) return;
    std::copy_n(heap, used, output);
    std::sort_heap(output, output + used, better);
}
