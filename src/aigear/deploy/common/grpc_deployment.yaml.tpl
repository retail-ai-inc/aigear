apiVersion: apps/v1
kind: Deployment
metadata:
  name: ${service_name}
spec:
  replicas: ${replicas}
  selector:
    matchLabels:
      app: ${service_name}
  template:
    metadata:
      labels:
        app: ${service_name}
    spec:
      terminationGracePeriodSeconds: ${termination_grace}
      containers:
      - name: ${service_name}
        image: ${service_image}
        imagePullPolicy: ${image_pull_policy}
        ${grpc_command}
        lifecycle:
          preStop:
            sleep:
              seconds: ${drain_seconds}
        startupProbe:
          ${startup_check}
          periodSeconds: 5
          timeoutSeconds: 15
          failureThreshold: 24
        readinessProbe:
          grpc:
            port: ${probe_port}
          periodSeconds: 3
          timeoutSeconds: 3
          failureThreshold: 2
        ports:
        - containerPort: ${service_ports}${asset_volume_mount}${asset_volume}
---

apiVersion: v1
kind: Service
metadata:
  name: ${service_name}
spec:
  type: ${service_type}
  ports:
    - port: ${port}
      targetPort: ${service_ports}
      protocol: TCP
  selector:
    app: ${service_name}
