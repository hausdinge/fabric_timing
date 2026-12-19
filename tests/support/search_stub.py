"""Stand-in minimum search for worker tests."""

from collections.abc import Mapping

from fabric_timing.programmable.minimum_search import Bounds, RegisterTimes


class SumSearch:
    """Return a bound derived from the inputs so that any mix-up shows."""

    def evaluate(self, regs: Mapping[str, RegisterTimes], *, pins: list[str]) -> Bounds:
        """Combine the first register time with each pin name.

        Parameters
        ----------
        regs : mapping
            Register clock times.
        pins : list of str
            Queried pins.

        Returns
        -------
        Bounds
            One bound per pin, naming the smallest register.
        """
        ff = min(regs)
        return {(pin, "rise"): (regs[ff][0] + len(pin), ff) for pin in pins}
