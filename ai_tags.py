"""
Tag all public photos with one AI model, for the photo pages. Nothing is sent to Flickr.

This costs money, so it is only run by hand; it shows the estimated cost and asks first.
See ai_job.py for how it works. main.py shows the results at the next sync.

The model is ai_tags_model in settings.yaml. Results are saved in ai_tags.json, and
everything shown on screen is also written to logs/ai_tags.log.

Usage:
    uv run ai_tags.py --dry-run     # show what would be done and the cost; no AI calls
    uv run ai_tags.py --limit 20    # only the 20 newest photos that are missing
    uv run ai_tags.py               # all photos without AI tags
    uv run ai_tags.py --update      # also redo changed photos and tags from an older prompt
"""

import re

import ai_descriptions
import ai_job
from ai_client import DescribeError

_MAX_TAGS = 15
_MAX_LENGTH = 40  # a longer "tag" means the model wrote sentences instead of a list


def parse_tags(result: dict) -> dict:
    """Replace the answer's "text" with a list of "tags"."""
    text = re.sub(r"^\W*tags\s*:", "", result["text"], flags=re.IGNORECASE)
    tags: dict[str, str] = {}
    for part in text.split(","):
        tag = part.strip(" .#*`\"'“”‘’")
        if len(tag) > _MAX_LENGTH:
            raise DescribeError(f"not a list of tags: {result['text'][:200]}")
        key = ai_descriptions.tag_key(tag)
        if key:
            tags.setdefault(key, tag)
    if not tags:
        raise DescribeError(f"no tags in the answer: {result['text'][:200]}")
    rest = {k: v for k, v in result.items() if k != "text"}
    return {"tags": list(tags.values())[:_MAX_TAGS], **rest}


JOB = ai_job.Job(
    program="ai_tags.py",
    model_setting="ai_tags_model",
    data_file=ai_descriptions.TAGS,
    system_prompt="tags_system.txt",
    one="AI tags",
    many="tags",
    verb="tag",
    done="tagged",
    parse=parse_tags,
)

if __name__ == "__main__":
    ai_job.main(JOB)
