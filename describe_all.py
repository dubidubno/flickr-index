"""
Describe all public photos with one AI model, for the photo pages.

This costs money, so it is only run by hand; it shows the estimated cost and asks first.
See ai_job.py for how it works. main.py shows the results at the next sync.

The model is ai_description_model in settings.yaml. Results are saved in ai_descriptions.json,
and everything shown on screen is also written to logs/describe_all.log.

Usage:
    uv run describe_all.py --dry-run     # show what would be done and the cost; no AI calls
    uv run describe_all.py --limit 20    # only the 20 newest photos that are missing
    uv run describe_all.py               # all photos without a description
    uv run describe_all.py --update      # also redo changed photos and texts from an older prompt
"""

import ai_descriptions
import ai_job

JOB = ai_job.Job(
    program="describe_all.py",
    model_setting="ai_description_model",
    data_file=ai_descriptions.DESCRIPTIONS,
    system_prompt="caption_system.txt",
    one="an AI description",
    many="descriptions",
    verb="describe",
    done="described",
)

if __name__ == "__main__":
    ai_job.main(JOB)
