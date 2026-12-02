FROM flink:2.1.3-scala_2.12-java17 AS flinkbase
FROM eclipse-temurin:17-jdk AS build
COPY --from=flinkbase /opt/flink/lib /flink-libs
COPY fetch-jars.sh /tmp/fetch-jars.sh
RUN sh /tmp/fetch-jars.sh
WORKDIR /src
COPY *.java ./
RUN mkdir -p /classes && javac -encoding UTF-8 -cp '/flink-libs/*' -d /classes *.java && jar cf /app.jar -C /classes .
COPY test/NormalizeMessageTest.java test/
RUN javac -encoding UTF-8 -cp '/classes:/flink-libs/*' -d /tests test/NormalizeMessageTest.java && java -cp '/tests:/classes:/flink-libs/*' voc.NormalizeMessageTest

FROM flinkbase
COPY --from=build /flink-libs/flink-sql-connector-kafka.jar /opt/flink/lib/
RUN mkdir -p /opt/flink/usrlib /opt/flink/checkpoints && chown flink:flink /opt/flink/checkpoints
COPY --from=build /app.jar /opt/flink/usrlib/voc-standardizer.jar
COPY --from=build /flink-libs/jakarta-*.jar /flink-libs/postgresql.jar /opt/flink/lib/
