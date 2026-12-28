from django.http import HttpResponse


def unavailable(request, *args, **kwargs):  # noqa: ARG001
    return HttpResponse("This action requires an external service.", status=503)


def __getattr__(name):
    if name.startswith("_"):
        raise AttributeError(name)
    return unavailable
