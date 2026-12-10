from rest_framework import mixins, viewsets

from experimenter.experiments.api.cache import CachedListMixin
from experimenter.experiments.api.v9.serializers import NimbusExperimentSerializer
from experimenter.experiments.models import NimbusExperiment


class NimbusExperimentViewSet(
    CachedListMixin,
    mixins.RetrieveModelMixin,
    mixins.ListModelMixin,
    viewsets.GenericViewSet,
):
    lookup_field = "slug"
    # The experiments Highwind analyses: the ones running now, and the ones that have
    # finished, since a run can be asked for again long after an experiment ends.
    queryset = (
        NimbusExperiment.objects.with_related()
        .exclude(
            status__in=[
                NimbusExperiment.Status.DRAFT,
                NimbusExperiment.Status.PREVIEW,
            ]
        )
        .order_by("slug")
    )
    serializer_class = NimbusExperimentSerializer
    cache_key_prefix = "v9:experiments"
