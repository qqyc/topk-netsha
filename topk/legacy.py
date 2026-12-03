"""Lossless behavioral replay of the original single-source C control flow."""
END = 2**32 - 1


def replay(scores, *, p, q, k, bypass=False):
    """Return forwarded (seq,score) pairs for a short trace and its two ENDs."""
    if p < 1 or q < 0 or k < 1 or any(score < 0 or score >= END for score in scores):
        raise ValueError("legacy replay expects positive P/K and scores in [0, UINT32_MAX)")
    packets = list(enumerate(scores))
    if bypass:
        return packets[:k]

    vacant = (0, END)
    slots = [vacant] * (p + q)
    output = []
    sent = 0
    temporary_threshold = END
    cutoff = END
    stage = 1
    stage2_count = 0

    def insert(packet, size):
        slots[size - 1] = packet
        for index in range(size - 1, 0, -1):
            if slots[index][1] < slots[index - 1][1]:
                slots[index], slots[index - 1] = slots[index - 1], slots[index]

    for packet in [*packets, (len(scores), END), (len(scores), END)]:
        value = packet[1]
        if stage == 1:
            if value == END or sent >= k:
                cutoff = temporary_threshold
                stage = 2
                slots[:] = [vacant] * len(slots)
                if value == END:
                    continue
            # The C branch still inserts this packet in stage 1 after sent >= k.
            insert(packet, p + q)
            if slots[p - 1][1] != END:
                temporary_threshold = slots[p - 1][1]
                output.extend(slots[:p])
                sent += p
                slots[:p] = [vacant] * p
        elif value == END:
            output.extend(row for row in slots if row[1] < cutoff)
            break
        elif value < cutoff:
            insert(packet, p)
            stage2_count += 1
            if stage2_count == p:
                output.extend(slots[:p])
                slots[:p] = [vacant] * p
                stage2_count = 0
    return output


def receiver_view(forwarded, k):
    seen = set()
    result = []
    for seq, score in forwarded:
        bucket = ((1315423911 + seq) % 2**32) % 100003
        if bucket not in seen:
            seen.add(bucket)
            result.append((seq, score))
            if len(result) == k:
                break
    return result
