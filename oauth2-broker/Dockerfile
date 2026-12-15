FROM --platform=$BUILDPLATFORM maven:3.9.12-eclipse-temurin-21@sha256:c3c9d3ac4ce8431a3995c0318b8d390f448e693dd4fabc16e9b68d2e1f3d7b46 AS mailbox-proof
WORKDIR /build
COPY mailbox-proof/pom.xml ./
COPY mailbox-proof/src/ ./src/
RUN --mount=type=cache,id=mission-control-mailbox-maven,target=/root/.m2 \
    mvn --batch-mode --no-transfer-progress verify

FROM quay.io/keycloak/keycloak:26.8.2-3@sha256:7e66a96e4739239070aeaf72e4c5decf0f7f682cfc725b9f7ea2b336eaba38b3

ARG SOURCE_REVISION
LABEL org.opencontainers.image.revision=$SOURCE_REVISION

COPY --chown=1000:0 themes/braingeneers/ /opt/keycloak/themes/braingeneers/
COPY --from=mailbox-proof --chown=1000:0 /build/target/mailbox-proof.jar /opt/keycloak/providers/mailbox-proof.jar
