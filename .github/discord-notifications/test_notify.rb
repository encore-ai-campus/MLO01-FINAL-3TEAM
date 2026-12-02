require "minitest/autorun"
require_relative "notify"

class DiscordNoticeTest < Minitest::Test
  D = DiscordNotice
  REPO = "team/project"
  SHA = "a" * 40
  URL = "https://discord.com/api/webhooks/#{'1' * 18}/#{'X' * 48}"
  RESPONSE = Struct.new(:code, :headers, :body) { def [](key); headers[key]; end }

  def pr(action, merged)
    {"action"=>action, "repository"=>{"full_name"=>REPO}, "pull_request"=>{"number"=>25, "title"=>"hello @everyone\nhttps://example.org/private",
     "body"=>"never-send-body", "merged"=>merged, "user"=>{"login"=>"author"}, "merged_by"=>{"login"=>"merger"},
     "head"=>{"ref"=>"feature/topic"}, "base"=>{"ref"=>"develop"}}}
  end

  def run_event(status, conclusion)
    {"action"=>"completed", "repository"=>{"full_name"=>REPO}, "workflow_run"=>{"name"=>"Develop local release",
     "id"=>99, "run_attempt"=>2, "head_sha"=>SHA, "status"=>status, "conclusion"=>conclusion,
     "event"=>"pull_request", "head_branch"=>"feature/test", "pull_requests"=>[{"number"=>25}]}}
  end

  def test_pr_selection_and_minimum_fields
    opened = D.event("pull_request_target", pr("opened", false), REPO)
    assert_equal({"parse"=>[]}, opened["allowed_mentions"])
    embed = opened["embeds"][0]
    assert_equal "PR 생성", embed["title"]
    assert_equal "https://github.com/team/project/pull/25", embed["url"]
    refute_match(/never-send-body|@everyone|example\.org/, JSON.generate(opened))
    assert_equal "PR 병합", D.event("pull_request_target", pr("closed", true), REPO)["embeds"][0]["title"]
    assert_nil D.event("pull_request_target", pr("closed", false), REPO)
    assert_nil D.event("pull_request_target", pr("synchronize", false), REPO)
    assert_nil D.event("pull_request_target", pr("opened", false), "other/repo")
  end

  def test_ci_only_final_and_same_attempt
    assert_nil D.event("workflow_run", run_event("in_progress", nil), REPO)
    D::RESULTS.each do |result, label|
      observed = []
      data = D.event("workflow_run", run_event("completed",result), REPO,
                     ->(*args) { observed << args; "silver" })["embeds"].first
      assert_equal "CI · #{label}", data["title"]
      assert_equal "https://github.com/team/project/actions/runs/99/attempts/2", data["url"]
      assert_equal(D::ERRORS.include?(result) ? [[REPO,"99","2"]] : [], observed)
      assert_equal D::ERRORS.include?(result), data["fields"].any? { |f| f[:value]=="silver" }
    end
  end

  def test_cd_is_a_separate_result_and_has_no_host_or_raw_log
    assert_equal "시연 서버 배포 · 실패", D.cd(REPO,SHA,"failure")["embeds"][0]["title"]
    assert_equal "https://github.com/team/project/commit/#{SHA}", D.cd(REPO,SHA,"success")["embeds"][0]["url"]
    assert_raises(D::Error) { D.cd(REPO,"invalid","success") }
    assert_raises(D::Error) { D.cd(REPO,SHA,"pending") }
  end

  def test_sender_waits_for_receipt_and_handles_bounded_rate_limits
    calls, waits = [], []
    queue = [RESPONSE.new("429", {}, '{"retry_after":0.25}'), RESPONSE.new("200", {}, "{}")]
    payload = D.cd(REPO,SHA,"success")
    D.deliver(URL, payload, ->(u,r) { calls << [u,r]; queue.shift }, ->(s){ waits << s })
    assert_equal 2, calls.length
    assert_equal [0.25], waits
    assert_equal "wait=true", calls[0][0].query
    assert_equal JSON.parse(JSON.generate(payload)), JSON.parse(calls[0][1].body)
    %w[302 403 500].each do |code|
      err = assert_raises(D::Error){D.deliver(URL,{},->(*){RESPONSE.new(code,{},"sensitive")})}
      assert_equal "Discord 전송 실패 (HTTP #{code})", err.message
    end
    assert_raises(D::Error){D.deliver(URL,{},->(*){RESPONSE.new("429",{"Retry-After"=>"300"},"")},->(_){flunk})}
    [URL+"/github",URL.sub("discord.com","discord.com.other"),URL+"?x=y"].each do |bad|
      assert_raises(D::Error) { D.deliver(bad,{},->(*){flunk}) }
    end
  end

  def test_workflow_uses_trusted_code_and_does_not_follow_itself
    file = File.read(File.join(__dir__,"../workflows/discord-events.yml"))
    workflow = YAML.safe_load(file)
    triggers = workflow["on"] || workflow.fetch(true)
    assert_equal %w[opened closed], triggers["pull_request_target"]["types"]
    assert_equal ["completed"], triggers["workflow_run"]["types"]
    assert_equal ["Develop local release", "Model canary", "Classification worker"], triggers["workflow_run"]["workflows"]
    refute_includes triggers["workflow_run"]["workflows"], workflow["name"]
    assert_equal({"contents"=>"read","actions"=>"read"},workflow["permissions"])
    steps = workflow["jobs"]["notify"]["steps"]
    assert_equal '${{ github.event.repository.default_branch }}', steps[0]["with"]["ref"]
    assert_equal false, steps[0]["with"]["persist-credentials"]
    assert_equal "ruby .github/discord-notifications/notify.rb", steps[1]["run"]
  end
end
