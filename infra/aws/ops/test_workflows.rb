# frozen_string_literal: true

# Exercise the actual path filters for the two develop release gates.
require "yaml"

def workflow(name)
  path = File.expand_path("../../../.github/workflows/#{name}.yml", __dir__)
  yaml = YAML.safe_load(File.read(path))
  # Psych may treat the unquoted "on" key as a YAML 1.1 boolean.
  yaml.fetch("on") { yaml.fetch(true) }
end

def matches?(pattern, path)
  pattern.end_with?("/**") ? path.start_with?(pattern.delete_suffix("**")) : path == pattern
end

files = %w[
  infra/aws/web/main.tf
  infra/aws/README.md
  .github/workflows/infra-validate.yml
  .github/workflows/ghcr-web-pilot.yml
  .github/workflows/develop-local.yml
]
%w[develop-local ghcr-web-pilot].each do |name|
  events = workflow(name)
  push = events.fetch("push")
  raise "Unexpected branch or path allowlist" unless push["branches"] == ["develop"] && !push.key?("paths")
  raise "PR checks must remain enabled" if events.fetch("pull_request").key?("paths-ignore")

  raise "Every develop merge must run" if push.key?("paths-ignore")
end

events = workflow("infra-validate")
%w[push pull_request].each do |event|
  rule = events.fetch(event)
  raise "Unexpected validation branch" unless rule["branches"] == ["develop"]
  files.each do |file|
    raise "Uncovered #{file}" unless rule.fetch("paths").any? { |pattern| matches?(pattern, file) }
  end
end
puts "Release filters and infrastructure validation paths OK"
