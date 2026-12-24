"""A declared DistributedTE cost ceiling reaches the native model it builds."""

KINDS = ("capacity", "placement")


# Two routes of capacity 1 each: (a) costs 2 and 3, (b) costs 25 and 29 (two links each).
ROUTES = {
    "a": ((1, 1), (1, 2)),
    "b": ((12, 13), (14, 15)),
}
