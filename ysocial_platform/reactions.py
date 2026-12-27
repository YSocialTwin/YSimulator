"""How the reactions stored in the database are shown by a frontend that offers like and dislike."""

# The agents react with more words than the frontend has buttons (stored in upper case)
LIKE_TYPES = ("like", "love", "laugh")
DISLIKE_TYPES = ("dislike", "angry", "sad")


def shown_reaction(stored_type):
    """ "like", "dislike", or None for a reaction that is not shown (e.g. IGNORE)."""
    kind = str(stored_type or "").strip().lower()
    if kind in LIKE_TYPES:
        return "like"
    if kind in DISLIKE_TYPES:
        return "dislike"
    return None
