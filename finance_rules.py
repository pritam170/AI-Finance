import statistics


def is_unusual_amount(amount, prior):
    if len(prior) < 3:
        return False
    mean = statistics.mean(prior)
    sd = statistics.pstdev(prior)
    return amount > max(mean * 3, mean + 3 * sd)
