from django import template

from experimenter.experiments.api.v5.serializers import NimbusReviewSerializer

register = template.Library()


@register.filter
def get_item(dictionary, key):
    """Get an item from a dictionary or list by key/index."""
    if dictionary is None:
        return None
    try:
        return dictionary[key]
    except (KeyError, IndexError, TypeError):
        return None


@register.simple_tag
def get_branch_errors(validation_errors, is_reference, branch_index):
    """Get errors for a specific branch."""
    if is_reference:
        return validation_errors.get("reference_branch", {})
    treatment_branches = validation_errors.get("treatment_branches", [])
    try:
        return treatment_branches[branch_index]
    except (KeyError, IndexError, TypeError):
        return {}


@register.simple_tag
def get_branch_review_errors(validation_errors, experiment, branch):
    """Get review errors for a saved branch matched by id."""
    if branch is None or branch.id is None:
        return {}
    if branch.id == experiment.reference_branch_id:
        errors = validation_errors.get("reference_branch")
    else:
        treatment_ids = [b.id for b in experiment.treatment_branches]
        errors = get_item(
            validation_errors.get("treatment_branches"), treatment_ids.index(branch.id)
        )
    return errors if isinstance(errors, dict) else {}


@register.filter
def flatten_errors(errors):
    """Flatten nested serializer errors into a flat list of messages."""
    return NimbusReviewSerializer.flatten_messages(errors or [])
