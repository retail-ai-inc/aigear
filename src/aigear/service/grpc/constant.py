# gRPC server defaults — referenced by grpc_service, helm_chart, and deploy functions.
DEFAULT_GRPC_PORT = "50051" # nosec B104
DEFAULT_GRPC_HOST = "0.0.0.0" # nosec B104


def isolated_health_port(config, prediction_port):
    value = config.get("health_port")
    if value is None:
        return None
    if not str(value).isascii() or not str(value).isdigit():
        raise ValueError("health_port must be a numeric port")
    port = int(value)
    if not 1 <= port <= 65535 or port == int(prediction_port):
        raise ValueError("health_port must be in 1..65535 and distinct from prediction port")
    return port
