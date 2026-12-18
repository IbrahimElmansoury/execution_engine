ARG JAVA_VERSION=21

FROM eclipse-temurin:${JAVA_VERSION}-jdk

ARG MAVEN_VERSION=3.10.3
ARG GRADLE_VERSION=9.9.4

ARG MAVEN_SHA512=7d3df2acfb4fd2a6e0e2bd19509e336484cc7c205e6c26bdba4cf5656a6513ee64d97e8de0350eb484b8e905c9b4b0058b9a14086293fed788599b593a3c16ff

ARG GRADLE_SHA256=b2e9488498a2495d12f499d55c9a16fc48b1961ef051d384e13276e333de9f9b

# --------------------------------------------------
# Environment Configuration
# --------------------------------------------------

ENV HOME=/home/runner \
    MAVEN_HOME=/opt/maven \
    GRADLE_HOME=/opt/gradle \
    GRADLE_USER_HOME=/home/runner/.gradle

ENV PATH="${MAVEN_HOME}/bin:${GRADLE_HOME}/bin:${PATH}"

# --------------------------------------------------
# System Engineering Utilities
# --------------------------------------------------

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential \
        ca-certificates \
        curl \
        file \
        git \
        jq \
        passwd \
        procps \
        unzip \
        wget \
        zip \
    && rm -rf /var/lib/apt/lists/*

# --------------------------------------------------
# Install Apache Maven
# --------------------------------------------------

RUN set -eux; \
    curl -fsSL --retry 3 \
        "https://dlcdn.apache.org/maven/maven-3/${MAVEN_VERSION}/binaries/apache-maven-${MAVEN_VERSION}-bin.tar.gz" \
        -o /tmp/maven.tar.gz; \
    echo "${MAVEN_SHA512}  /tmp/maven.tar.gz" | sha512sum -c -; \
    tar -xzf /tmp/maven.tar.gz -C /opt; \
    ln -s "/opt/apache-maven-${MAVEN_VERSION}" /opt/maven; \
    rm /tmp/maven.tar.gz

# --------------------------------------------------
# Install Gradle
# --------------------------------------------------

RUN set -eux; \
    curl -fsSL --retry 3 \
        "https://services.gradle.org/distributions/gradle-${GRADLE_VERSION}-bin.zip" \
        -o /tmp/gradle.zip; \
    echo "${GRADLE_SHA256}  /tmp/gradle.zip" | sha256sum -c -; \
    unzip -q /tmp/gradle.zip -d /opt; \
    ln -s "/opt/gradle-${GRADLE_VERSION}" /opt/gradle; \
    rm /tmp/gradle.zip

# --------------------------------------------------
# Non-root Execution User
# --------------------------------------------------

RUN groupadd --gid 10001 runner \
    && useradd \
        --uid 10001 \
        --gid 10001 \
        --create-home \
        --shell /usr/sbin/nologin \
        runner \
    && mkdir -p \
        /workspace \
        /home/runner/.m2 \
        /home/runner/.gradle \
    && chown -R runner:runner \
        /workspace \
        /home/runner

# --------------------------------------------------
# Runtime Defaults
# --------------------------------------------------

WORKDIR /workspace

USER runner

CMD ["java", "--version"]