with
    authors as (
        select *
        from
            (
                values
                    {%- for author in var("authors") -%}
                        ('{{ author.name }}', '{{  author.organization }}')
                        {%- if not loop.last %}, {%- endif -%}
                    {%- endfor -%}
            ) author(name, organization)
    )

select
    pull_requests.title,
    pull_requests.body,
    pull_requests.user_login as author,
    authors.organization as author_organization,
    pull_requests.author_association,
    pull_requests.owner_and_repository.full_repository_name,
    pull_requests.owner_and_repository.owner,
    pull_requests.owner_and_repository.repository,
    pull_requests.state,
    pull_requests.draft,
    pull_requests.comments,
    pull_requests.created_at,
    pull_requests.pr_metadata_verified,
    pull_requests.updated_at,
    pull_requests.closed_at,
    pull_requests.pull_request_merged_at as merged_at,
    pull_requests.reactions_total_count,
    pull_requests.html_url as url,
    nullif(trim(coalesce(pull_requests.pr_author_login, '')), '') as pr_author_login,
    nullif(trim(coalesce(pull_requests.head_ref_name, '')), '') as head_ref_name,
    nullif(trim(coalesce(pull_requests.commit_authors, '')), '') as commit_authors,
    nullif(trim(coalesce(pull_requests.co_authored_by, '')), '') as co_authored_by,
    nullif(trim(coalesce(pull_requests.agent_tools, '')), '') as agent_tools,
    nullif(trim(coalesce(pull_requests.agent_signals, '')), '') as agent_signals,
    coalesce(trim(pull_requests.agent_tools), '') != '' as is_agent_assisted,
from {{ ref("int_pull_requests") }} as pull_requests
left join authors on pull_requests.user_login = authors.name
