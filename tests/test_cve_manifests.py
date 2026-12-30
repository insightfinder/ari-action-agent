import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cve_agent.manifests import (  # noqa: E402
    allowed_files, family_candidates, family_stragglers, kind_for, normalize, pinned_versions,
)
from cve_agent.versions import choose_fixed, compare, remediates  # noqa: E402


@pytest.mark.parametrize(
    "older, newer",
    [
        ("2.22.4", "2.23.1"), ("4.1.137.Final", "4.1.141.Final"), ("1.5.4-beta11", "1.5.4"), ("1.5.3", "1.5.4-beta11"),
        ("1.5.7-25", "1.5.7-28"), ("v1.9.0", "1.10.0"), ("6.0.0b1", "6.0.0"), ("6.0.0rc1", "6.0.0"), ("2.9", "2.10"),
    ],
)
def test_version_order(older, newer):
    assert compare(older, newer) < 0
    assert compare(newer, older) > 0


def test_equal_versions():
    assert compare("4.1.141.Final", "4.1.141") == 0
    assert compare("v1.2", "1.2.0") == 0


def test_a_version_above_another_lines_fix_is_still_vulnerable():
    fixed = "2.21.6, 2.23.1"
    assert remediates("2.21.7", fixed)
    assert not remediates("2.22.4", fixed)
    assert remediates("2.24.0", fixed)
    assert choose_fixed("2.21.3", fixed) == "2.21.6"
    assert choose_fixed("2.22.4", fixed) == "2.23.1"


POM = """<project xmlns="http://maven.apache.org/POM/4.0.0">
  <properties><netty.version>4.1.137.Final</netty.version></properties>
  <dependencyManagement><dependencies>
    <dependency><groupId>com.fasterxml.jackson</groupId><artifactId>jackson-bom</artifactId>
      <version>{bom}</version><type>pom</type><scope>import</scope></dependency>
    <dependency><groupId>io.netty</groupId><artifactId>netty-codec</artifactId><version>${{netty.version}}</version></dependency>
    <dependency><groupId>io.netty</groupId><artifactId>netty-tcnative</artifactId><version>2.0.74.Final</version></dependency>
  </dependencies></dependencyManagement>
  <dependencies>
    <dependency><groupId>org.x</groupId><artifactId>y</artifactId><version>1.0</version>
      <exclusions><exclusion><groupId>com.fasterxml.jackson.core</groupId><artifactId>jackson-databind</artifactId></exclusion></exclusions>
    </dependency>
    <dependency><groupId>com.fasterxml.jackson.core</groupId><artifactId>jackson-core</artifactId><version>{core}</version></dependency>
    <dependency><groupId>com.fasterxml.jackson.core</groupId><artifactId>jackson-annotations</artifactId><version>{annotations}</version></dependency>
    <!-- <dependency><groupId>a</groupId><artifactId>commented</artifactId><version>1</version></dependency> -->
  </dependencies>
</project>"""


def pom(bom="2.22.4", core="2.22.4", annotations="2.22"):
    return {"pom.xml": POM.format(bom=bom, core=core, annotations=annotations)}


def test_maven_pins_come_from_the_entry_the_property_or_the_family_bom():
    assert pinned_versions(pom(), "maven", "com.fasterxml.jackson.core:jackson-core") == ["2.22.4"]
    assert pinned_versions(pom(), "maven", "com.fasterxml.jackson.core:jackson-databind") == ["2.22.4"]
    assert pinned_versions(pom(), "maven", "io.netty:netty-codec") == ["4.1.137.Final"]
    assert pinned_versions(pom(), "maven", "a:commented") == []


def test_a_family_member_left_behind_is_reported():
    # insightfinder/InfrastructureCore pull requests 18797 and 18823 did exactly this.
    package = "com.fasterxml.jackson.core:jackson-core"
    left = family_stragglers(pom(), pom("2.23.1", "2.23.1", "2.22"), "maven", package, "2.23.1")
    assert left == ["com.fasterxml.jackson.core:jackson-annotations 2.22"]
    assert family_stragglers(pom(), pom("2.23.1", "2.23.1", "2.23"), "maven", package, "2.23.1") == []


def test_a_separately_versioned_member_is_not_a_straggler():
    after = {"pom.xml": pom()["pom.xml"].replace("4.1.137.Final", "4.1.141.Final")}
    assert family_stragglers(pom(), after, "maven", "io.netty:netty-codec", "4.1.141.Final") == []


KAFKA = "org.apache.kafka:kafka-clients"


def kafka_pom(clients="3.9.2", streams="3.8.1"):
    entry = "<dependency><groupId>org.apache.kafka</groupId><artifactId>{}</artifactId><version>{}</version></dependency>"
    unrelated = ("<dependency><groupId>org.testcontainers</groupId><artifactId>kafka</artifactId>"
                 "<version>1.19.8</version></dependency>")
    entries = entry.format("kafka-clients", clients) + entry.format("kafka-streams", streams) + unrelated
    return {"pom.xml": f"<project><dependencies>{entries}</dependencies></project>"}


STREAMS = "org.apache.kafka:kafka-streams"


def _kafka_left(before, after, target, current="3.9.2"):
    members = family_candidates(before, "maven", KAFKA, current, target)
    return family_stragglers(before, after, "maven", KAFKA, target, current, members)


def test_a_new_major_takes_members_on_any_release_of_the_old_one():
    # insightfinder/InfrastructureCore pull requests 18871 and 18874 left kafka-streams at 3.8.1.
    assert family_candidates(kafka_pom(), "maven", KAFKA, "3.9.2", "4.3.2") == [STREAMS]
    assert _kafka_left(kafka_pom(), kafka_pom("4.3.2"), "4.3.2") == [f"{STREAMS} 3.8.1"]
    assert _kafka_left(kafka_pom(), kafka_pom("4.3.2", "4.3.2"), "4.3.2") == []


def test_a_mix_the_branch_already_had_is_left_alone_within_one_major():
    assert _kafka_left(kafka_pom(), kafka_pom("3.9.3"), "3.9.3") == []
    assert _kafka_left(kafka_pom("3.9.2", "3.9.2"), kafka_pom("3.9.3", "3.9.2"), "3.9.3") == [f"{STREAMS} 3.9.2"]


def test_a_candidate_that_is_not_a_member_is_not_reported():
    assert family_stragglers(kafka_pom(), kafka_pom("4.3.2"), "maven", KAFKA, "4.3.2", "3.9.2", []) == []


def test_a_package_that_was_only_transitive_is_compared_by_the_scanned_version():
    core, pdfbox = "io.github.openhtmltopdf:openhtmltopdf-core", "io.github.openhtmltopdf:openhtmltopdf-pdfbox"
    before = {"pom.xml": "<project><dependencies><dependency><groupId>io.github.openhtmltopdf</groupId>"
              "<artifactId>openhtmltopdf-pdfbox</artifactId><version>1.1.97</version></dependency></dependencies></project>"}
    assert family_candidates(before, "maven", core, "1.1.97", "1.2.12") == [pdfbox]
    assert family_candidates(before, "maven", core, "", "1.2.12") == []


def test_listed_families_and_other_ecosystems_need_no_lookup():
    assert family_candidates(pom(), "maven", "com.fasterxml.jackson.core:jackson-core", "2.22.4", "2.23.1") == []
    assert family_candidates({"go.mod": "module m"}, "gomod", "golang.org/x/net", "v0.1.0", "v0.2.0") == []


def test_a_separately_versioned_member_stays_out_of_a_new_major_too():
    after = {"pom.xml": pom()["pom.xml"].replace("4.1.137.Final", "5.0.1.Final")}
    assert family_stragglers(pom(), after, "maven", "io.netty:netty-codec", "5.0.1.Final") == []


BOOT_POM = """<project xmlns="http://maven.apache.org/POM/4.0.0">
  <parent><groupId>org.springframework.boot</groupId><artifactId>spring-boot-starter-parent</artifactId><version>{boot}</version></parent>
  <properties>{properties}</properties>
  <dependencies>
    <dependency><groupId>com.fasterxml.jackson.core</groupId><artifactId>jackson-databind</artifactId>{databind}</dependency>
  </dependencies>
</project>"""

JACKSON_2 = "com.fasterxml.jackson.core:jackson-databind"
JACKSON_3 = "tools.jackson.core:jackson-databind"


def boot_pom(two="2.21.7", three="3.1.7", boot="4.1.1", databind=""):
    properties = f"<jackson-2-bom.version>{two}</jackson-2-bom.version>" if two else ""
    properties += f"<jackson-bom.version>{three}</jackson-bom.version>"
    return {"pom.xml": BOOT_POM.format(boot=boot, properties=properties, databind=databind)}


def test_a_spring_boot_property_pins_the_packages_it_manages():
    texts = boot_pom("2.21.10", "3.1.10")
    assert pinned_versions(texts, "maven", JACKSON_2) == ["2.21.10"]
    assert pinned_versions(texts, "maven", "com.fasterxml.jackson.core:jackson-core") == ["2.21.10"]
    assert pinned_versions(texts, "maven", JACKSON_3) == ["3.1.10"]
    assert pinned_versions(texts, "maven", "io.netty:netty-codec") == []
    assert pinned_versions(boot_pom(None, "2.19.4", boot="3.5.3"), "maven", JACKSON_2) == ["2.19.4"]


def test_an_entry_wins_over_the_property_and_the_parent_must_be_spring_boot():
    texts = boot_pom(databind="<version>2.21.10</version>")
    assert pinned_versions(texts, "maven", JACKSON_2) == ["2.21.10"]
    other = {"pom.xml": boot_pom()["pom.xml"].replace("org.springframework.boot", "com.example")}
    assert pinned_versions(other, "maven", JACKSON_2) == []


def test_a_property_left_behind_is_reported():
    before = boot_pom()
    split = boot_pom(databind="<version>2.21.10</version>")
    assert family_stragglers(before, split, "maven", JACKSON_2, "2.21.10") == ["property jackson-2-bom.version 2.21.7"]
    assert family_stragglers(before, boot_pom("2.21.10"), "maven", JACKSON_2, "2.21.10") == []


def test_the_kafka_property_is_read_and_checked():
    def boot(version, streams=""):
        texts = boot_pom(databind="<version>2.21.10</version>")["pom.xml"]
        extra = f"<dependency><groupId>org.apache.kafka</groupId><artifactId>kafka-streams</artifactId>{streams}</dependency>"
        return {"pom.xml": texts.replace("<properties>", f"<properties><kafka.version>{version}</kafka.version>")
                .replace("</dependencies>", extra + "</dependencies>")}

    assert pinned_versions(boot("3.9.2"), "maven", KAFKA) == ["3.9.2"]
    assert _kafka_left(boot("3.9.2"), boot("4.3.2"), "4.3.2") == []
    pinned = "<version>3.8.1</version>"
    assert _kafka_left(boot("3.9.2", pinned), boot("4.3.2", pinned), "4.3.2") == [f"{STREAMS} 3.8.1"]
    explicit = {"pom.xml": boot("3.9.2")["pom.xml"].replace(
        "</dependencies>", kafka_pom("4.3.2", "4.3.2")["pom.xml"].split("<dependencies>")[1].split("</project>")[0])}
    assert _kafka_left(boot("3.9.2"), explicit, "4.3.2") == ["property kafka.version 3.9.2"]


def test_go_pins():
    text = "module m\n\nrequire (\n\tgolang.org/x/net v0.30.0 // indirect\n\tgolang.org/x/network v0.1.0\n)\n"
    assert pinned_versions({"go.mod": text}, "gomod", "golang.org/x/net") == ["v0.30.0"]
    replaced = text + "replace golang.org/x/net => github.com/fork/net v0.31.0\n"
    assert pinned_versions({"go.mod": replaced}, "gomod", "golang.org/x/net") == ["v0.31.0"]


def test_npm_pins_include_workspace_overrides():
    texts = {
        "package.json": '{"dependencies": {"axios": "^1.7.0", "left": "workspace:*"}}',
        "pnpm-workspace.yaml": "overrides:\n  '@babel/core': 7.26.0\n  form-data@<4.0.4: '>=4.0.4'\n",
    }
    assert pinned_versions(texts, "npm", "axios") == ["1.7.0"]
    assert pinned_versions(texts, "npm", "@babel/core") == ["7.26.0"]
    assert pinned_versions(texts, "npm", "form-data") == ["4.0.4"]
    assert pinned_versions(texts, "npm", "left") == []


def test_pip_pins():
    text = "# comment\nPyYAML>=6.0.1  # why\nuvicorn[standard]==0.30.0; python_version > '3.8'\nrequests\n"
    assert pinned_versions({"r": text}, "pip", "pyyaml") == ["6.0.1"]
    assert pinned_versions({"r": text}, "pip", "uvicorn") == ["0.30.0"]
    assert pinned_versions({"r": text}, "pip", "requests") == []


def test_lock_files_map_to_the_manifest_people_edit():
    assert normalize("web/pnpm-lock.yaml", kind_for("web/pnpm-lock.yaml")) == "web/package.json"
    assert normalize("go.sum", kind_for("go.sum")) == "go.mod"
    assert "web/pnpm-lock.yaml" in allowed_files("web/package.json", "npm")
    assert allowed_files("pom.xml", "maven") == {"pom.xml"}
