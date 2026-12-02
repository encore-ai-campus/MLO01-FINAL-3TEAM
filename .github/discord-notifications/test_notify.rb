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
     "path"=>".github/workflows/develop-local.yml", "head_repository"=>{"full_name"=>REPO},
     "event"=>"pull_request", "head_branch"=>"feature/test", "pull_requests"=>[{"number"=>25,"base"=>{"ref"=>"develop"}}]}}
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
    [["opened",false],["closed",true]].each do |action,merged|
      other = pr(action,merged)
      other["pull_request"]["head"]["ref"] = "develop"
      other["pull_request"]["base"]["ref"] = "main"
      assert_nil D.event("pull_request_target",other,REPO)
    end
  end

  def test_develop_push_and_feature_pr_only
    e = run_event("completed","success")
    run = e["workflow_run"]
    assert_includes D.event("workflow_run",e,REPO)["embeds"][0]["fields"].map { |f| f[:value] }, "feature/test → develop"
    run["pull_requests"][0]["base"]["ref"] = "main"
    assert_nil D.event("workflow_run",e,REPO,pulls: ->(*) { flunk })
    run.update("event"=>"push","head_branch"=>"develop","pull_requests"=>[])
    assert D.event("workflow_run",e,REPO,pulls: ->(*) { flunk })
    %w[main feature/test].each do |branch|
      run["head_branch"] = branch
      assert_nil D.event("workflow_run", e, REPO)
    end
    run["head_branch"] = "develop"
    run["head_repository"]["full_name"] = "other/fork"
    assert_nil D.event("workflow_run",e,REPO)
    run["head_repository"]["full_name"] = REPO
    run["path"] = ".github/workflows/model-canary.yml"
    assert_nil D.event("workflow_run",e,REPO)
    run["path"] = D::RELEASE_WORKFLOW
    run["event"] = "workflow_dispatch"
    assert_nil D.event("workflow_run",e,REPO)
  end

  def test_missing_pr_metadata_is_resolved_by_commit_source_repo_and_branch
    e = run_event("completed","success")
    run = e["workflow_run"]
    run.update("pull_requests"=>[], "head_repository"=>{"full_name"=>"contributor/fork"})
    target = {"number"=>25, "base"=>{"ref"=>"develop","repo"=>{"full_name"=>REPO}},
              "head"=>{"ref"=>"feature/test","repo"=>{"full_name"=>"contributor/fork"}}}
    other_source = target.merge("number"=>26, "head"=>{"ref"=>"another","repo"=>{"full_name"=>"contributor/fork"}})
    other_fork = target.merge("number"=>27, "head"=>{"ref"=>"feature/test","repo"=>{"full_name"=>"other/fork"}})
    negative = target.merge("base"=>{"ref"=>"main","repo"=>{"full_name"=>REPO}})
    card = D.event("workflow_run",e,REPO,pulls: ->(repo,sha) {
      assert_equal [REPO,SHA], [repo,sha]
      [other_source,other_fork,target]
    })
    assert_equal "#25", card["embeds"][0]["fields"].find { |f| f[:name]=="PR" }[:value]
    [[],[negative],[negative,target],[other_fork,other_source]].each do |results|
      assert_nil D.event("workflow_run",e,REPO,pulls: ->(*) { results })
    end
    assert_raises(D::Error) { D.event("workflow_run",e,REPO,pulls: ->(*) { raise D::Error }) }
  end

  def test_commit_lookup_reads_the_next_page
    paths = []
    D.stub(:read_api, ->(path) { paths << path; paths.size == 1 ? Array.new(100, {}) : [{"number"=>3}] }) do
      assert_equal 101, D.commit_pulls(REPO,SHA).size
    end
    assert_equal [1,2].map { |p| "/repos/#{REPO}/commits/#{SHA}/pulls?per_page=100&page=#{p}" }, paths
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
    assert_equal ["develop"], triggers["pull_request_target"]["branches"]
    assert_equal ["completed"], triggers["workflow_run"]["types"]
    assert_equal ["Develop local release"], triggers["workflow_run"]["workflows"]
    refute triggers["workflow_run"].key?("branches")
    refute_includes triggers["workflow_run"]["workflows"], workflow["name"]
    assert_equal({"contents"=>"read","actions"=>"read","pull-requests"=>"read"},workflow["permissions"])
    guard = workflow["jobs"]["notify"]["if"]
    assert_includes guard, "github.event.workflow_run.head_branch == 'develop'"
    assert_includes guard, "github.ref_type == 'branch'"
    assert_includes guard, "github.ref_name == 'develop'"
    steps = workflow["jobs"]["notify"]["steps"]
    assert_equal '${{ github.event.repository.default_branch }}', steps[0]["with"]["ref"]
    assert_equal false, steps[0]["with"]["persist-credentials"]
    assert_equal "ruby .github/discord-notifications/notify.rb", steps[1]["run"]
  end
end
