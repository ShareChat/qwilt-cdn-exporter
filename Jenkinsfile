pipeline {
  agent {
    kubernetes {
      label 'qwilt-cdn-exporter'
      yaml """
apiVersion: v1
kind: Pod
spec:
  containers:
    - name: dind
      image: sc-mum-armory.platform.internal/devops/dind:v2-oci
      securityContext:
        privileged: true
      env:
      - name: DOCKER_HOST
        value: tcp://localhost:2375
      - name: DOCKER_TLS_CERTDIR
        value: ""
      volumeMounts:
        - name: dind-storage
          mountPath: /var/lib/docker
      readinessProbe:
        tcpSocket:
          port: 2375
        initialDelaySeconds: 30
        periodSeconds: 10
      livenessProbe:
        tcpSocket:
          port: 2375
        initialDelaySeconds: 30
        periodSeconds: 20
    - name: builder
      image: sc-mum-armory.platform.internal/devops/builder-image-armory:native-demand-v1
      imagePullPolicy: Always
      command:
        - sleep
        - infinity
      env:
        - name: DOCKER_HOST
          value: tcp://localhost:2375
        - name: DOCKER_BUILDKIT
          value: "0"
      volumeMounts:
        - name: jenkins-sa
          mountPath: /root/.gcp/
  volumes:
    - name: dind-storage
      emptyDir: {}
    - name: jenkins-sa
      secret:
        secretName: jenkins-sa
"""
    }
  }

  environment {
    clouds = "gcp,oci"
    armory_build_mode = "artifact"
    armory_cache_repository = "sc-mum-armory.platform.internal/sharechat/armory-buildcache"
    armory_cache_scope = "qwilt-cdn-exporter/main"
    armory_native_workers = "false"
    target_platform = "linux/amd64,linux/arm64"
    app = "qwilt-cdn-exporter"
    sc_regions = "mumbai"
    imagetags = "latest"
    buildarg_DEPLOYMENT_ID = "qwilt-cdn-exporter-$GIT_COMMIT"
  }

  stages {
    stage('test') {
      steps {
        container('builder') {
          // Run the unit tests in the same base image the Dockerfile uses.
          sh '''
            docker run --rm -v "$PWD":/src -w /src python:3.12-slim \
              sh -c "pip install -q uv && uv sync --frozen && uv run pytest -q"
          '''
        }
      }
    }

    stage('build') {
      steps {
        container('builder') {
          script {
            if (!env.armory_native_workers.toBoolean()) {
              sh 'docker run -t --rm --privileged tonistiigi/binfmt --install all'
            }
          }
          sh "armory build -f Dockerfile -t qwilt-cdn-exporter"
        }
      }
    }

    stage('push') {
      when {
        branch 'main'
      }
      steps {
        container('builder') {
          sh "armory push"
        }
      }
    }
  }
}
