from rest_framework.routers import SimpleRouter

from experimenter.experiments.api.v9.views import NimbusExperimentViewSet

router = SimpleRouter()
router.register(r"experiments", NimbusExperimentViewSet, "nimbus-experiment-rest-v9")
urlpatterns = router.urls
