from modulus.core.resources.tool import function


@function("Returns true if x is even")
def foofn(x: int) -> bool:
    """
    Args:
        x: The integer to check
    """
    return x % 2 == 0
