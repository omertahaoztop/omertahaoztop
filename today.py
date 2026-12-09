import datetime
from dateutil import relativedelta
import requests
import os
from lxml import etree
import time
import hashlib
import re

# README markers the daily build updates
STATS_BEGIN = "<!-- STATS:BEGIN -->"
STATS_END = "<!-- STATS:END -->"

# Fine-grained personal access token with All Repositories access:
# Account permissions: read:Followers, read:Starring, read:Watching
# Repository permissions: read:Commit statuses, read:Contents, read:Issues, read:Metadata, read:Pull Requests
# Issues and pull requests permissions not needed at the moment, but may be used in the future
HEADERS = {'authorization': 'token '+ os.environ['ACCESS_TOKEN']}
USER_NAME = os.environ['USER_NAME'] # 'Andrew6rant'
SESSION = requests.Session()
QUERY_COUNT = {'user_getter': 0, 'follower_getter': 0, 'graph_repos_stars': 0, 'recursive_loc': 0, 'graph_commits': 0, 'loc_query': 0}


def daily_readme(birthday):
    """
    Returns the length of time since I was born
    e.g. 'XX years, XX months, XX days'
    """
    diff = relativedelta.relativedelta(datetime.datetime.today(), birthday)
    return '{} {}, {} {}, {} {}{}'.format(
        diff.years, 'year' + format_plural(diff.years), 
        diff.months, 'month' + format_plural(diff.months), 
        diff.days, 'day' + format_plural(diff.days),
        ' 🎂' if (diff.months == 0 and diff.days == 0) else '')


def format_plural(unit):
    """
    Returns a properly formatted number
    e.g.
    'day' + format_plural(diff.days) == 5
    >>> '5 days'
    'day' + format_plural(diff.days) == 1
    >>> '1 day'
    """
    return 's' if unit != 1 else ''


def _retry_delay(headers, attempt, is_rate_limit=False):
    retry_after = headers.get('Retry-After')
    if retry_after is not None:
        try:
            return min(120, max(1, int(retry_after)))
        except ValueError:
            pass
    reset_at = headers.get('X-RateLimit-Reset')
    if is_rate_limit and reset_at is not None:
        try:
            return min(120, max(1, int(reset_at) - int(time.time())))
        except ValueError:
            pass
    return min(60, 5 * (2 ** attempt)) if is_rate_limit else (2 ** attempt)


def graphql_request(func_name, query, variables, max_attempts=5):
    """
    Executes a GraphQL POST request with retries on transport, HTTP, empty JSON, and transient GraphQL errors.
    """
    non_retryable_gql_types = {'NOT_FOUND', 'FORBIDDEN', 'UNAUTHORIZED', 'VALIDATION_ERROR', 'PARSE_ERROR'}
    last_error = None
    for attempt in range(max_attempts):
        try:
            response = SESSION.post(
                'https://api.github.com/graphql',
                json={'query': query, 'variables': variables},
                headers=HEADERS,
                timeout=(10, 60),
            )
        except requests.exceptions.RequestException as exc:
            last_error = RuntimeError(f'{func_name} request error: {exc}', QUERY_COUNT)
            if attempt < max_attempts - 1:
                time.sleep(2 ** attempt)
                continue
            raise last_error from exc

        if response.status_code == 200:
            try:
                payload = response.json()
            except ValueError as exc:
                preview = response.text[:200]
                last_error = RuntimeError(
                    f'{func_name} returned invalid JSON on status 200 (len={len(response.text)}): {preview!r}',
                    QUERY_COUNT,
                )
                if attempt < max_attempts - 1:
                    time.sleep(2 ** attempt)
                    continue
                raise last_error from exc

            if isinstance(payload, dict) and payload.get('data') is not None and not payload.get('errors'):
                return payload

            errors = payload.get('errors') if isinstance(payload, dict) else payload
            last_error = RuntimeError(f'{func_name} returned GraphQL errors: {errors}', QUERY_COUNT)
            error_types = {
                err.get('type') for err in errors if isinstance(err, dict) and err.get('type')
            } if isinstance(errors, list) else set()
            if error_types and error_types.issubset(non_retryable_gql_types):
                raise last_error
            is_gql_rate_limit = 'RATE_LIMITED' in error_types
            if attempt < max_attempts - 1:
                time.sleep(_retry_delay(response.headers, attempt, is_rate_limit=is_gql_rate_limit))
                continue
            raise last_error

        is_rate_limit_403 = response.status_code == 403 and (
            'Retry-After' in response.headers
            or response.headers.get('X-RateLimit-Remaining') == '0'
            or 'rate limit' in response.text.lower()
        )
        if response.status_code in (429, 500, 502, 503, 504) or is_rate_limit_403:
            last_error = RuntimeError(
                f'{func_name} failed with status {response.status_code}: {response.text[:500]}',
                QUERY_COUNT,
            )
            if attempt < max_attempts - 1:
                time.sleep(_retry_delay(response.headers, attempt, is_rate_limit=is_rate_limit_403 or response.status_code == 429))
                continue
            raise last_error

        raise RuntimeError(
            f'{func_name} failed with status {response.status_code}: {response.text[:500]}',
            QUERY_COUNT,
        )

    raise last_error


def graph_commits(start_date, end_date):
    """
    Uses GitHub's GraphQL v4 API to return my total commit count
    """
    query_count('graph_commits')
    query = '''
    query($start_date: DateTime!, $end_date: DateTime!, $login: String!) {
        user(login: $login) {
            contributionsCollection(from: $start_date, to: $end_date) {
                contributionCalendar {
                    totalContributions
                }
            }
        }
    }'''
    variables = {'start_date': start_date,'end_date': end_date, 'login': USER_NAME}
    payload = graphql_request(graph_commits.__name__, query, variables)
    return int(payload['data']['user']['contributionsCollection']['contributionCalendar']['totalContributions'])


def graph_repos_stars(count_type, owner_affiliation):
    """
    Uses GitHub's GraphQL v4 API to return my total repository or star count across all pages.
    """
    query = '''
    query ($owner_affiliation: [RepositoryAffiliation], $login: String!, $cursor: String) {
        user(login: $login) {
            repositories(first: 100, after: $cursor, ownerAffiliations: $owner_affiliation) {
                totalCount
                edges {
                    node {
                        ... on Repository {
                            nameWithOwner
                            stargazers {
                                totalCount
                            }
                        }
                    }
                }
                pageInfo {
                    endCursor
                    hasNextPage
                }
            }
        }
    }'''
    if count_type not in ('repos', 'stars'):
        raise ValueError(f'Unsupported count_type: {count_type!r}')
    cursor = None
    total_stars = 0
    while True:
        query_count('graph_repos_stars')
        variables = {'owner_affiliation': owner_affiliation, 'login': USER_NAME, 'cursor': cursor}
        payload = graphql_request(graph_repos_stars.__name__, query, variables)
        repos = payload['data']['user']['repositories']
        if count_type == 'repos':
            return repos['totalCount']
        total_stars += stars_counter(repos['edges'])
        if not repos['edges'] or not repos['pageInfo']['hasNextPage'] or not repos['pageInfo']['endCursor']:
            return total_stars
        cursor = repos['pageInfo']['endCursor']


def recursive_loc(owner, repo_name, data, cache_comment, addition_total=0, deletion_total=0, my_commits=0, cursor=None):
    """
    Uses GitHub's GraphQL v4 API and cursor pagination to fetch 100 commits from a repository at a time
    """
    query = '''
    query ($repo_name: String!, $owner: String!, $cursor: String) {
        repository(name: $repo_name, owner: $owner) {
            defaultBranchRef {
                target {
                    ... on Commit {
                        history(first: 100, after: $cursor) {
                            totalCount
                            edges {
                                node {
                                    ... on Commit {
                                        committedDate
                                    }
                                    author {
                                        user {
                                            id
                                        }
                                    }
                                    deletions
                                    additions
                                }
                            }
                            pageInfo {
                                endCursor
                                hasNextPage
                            }
                        }
                    }
                }
            }
        }
    }'''
    while True:
        query_count('recursive_loc')
        variables = {'repo_name': repo_name, 'owner': owner, 'cursor': cursor}
        try:
            payload = graphql_request('recursive_loc', query, variables)
        except Exception:
            force_close_file(data, cache_comment)
            raise

        repo = payload['data']['repository']
        default_branch = repo.get('defaultBranchRef') if repo else None
        if default_branch is None or not default_branch.get('target') or 'history' not in default_branch['target']:
            return addition_total, deletion_total, my_commits

        history = default_branch['target']['history']
        for node in history['edges']:
            author = node['node'].get('author')
            if author and author.get('user') == OWNER_ID:
                my_commits += 1
                addition_total += node['node']['additions']
                deletion_total += node['node']['deletions']

        if not history['edges'] or not history['pageInfo']['hasNextPage'] or not history['pageInfo']['endCursor']:
            return addition_total, deletion_total, my_commits
        cursor = history['pageInfo']['endCursor']


def loc_query(owner_affiliation, comment_size=0, force_cache=False):
    """
    Uses GitHub's GraphQL v4 API to query all the repositories I have access to (with respect to owner_affiliation)
    Queries 60 repos at a time, because larger queries give a 502 timeout error and smaller queries send too many
    requests and also give a 502 error.
    Returns the total number of lines of code in all repositories
    """
    query = '''
    query ($owner_affiliation: [RepositoryAffiliation], $login: String!, $cursor: String) {
        user(login: $login) {
            repositories(first: 60, after: $cursor, ownerAffiliations: $owner_affiliation) {
            edges {
                node {
                    ... on Repository {
                        nameWithOwner
                        defaultBranchRef {
                            target {
                                ... on Commit {
                                    history {
                                        totalCount
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
                pageInfo {
                    endCursor
                    hasNextPage
                }
            }
        }
    }'''
    cursor = None
    edges = []
    while True:
        query_count('loc_query')
        variables = {'owner_affiliation': owner_affiliation, 'login': USER_NAME, 'cursor': cursor}
        payload = graphql_request(loc_query.__name__, query, variables)
        repos = payload['data']['user']['repositories']
        edges.extend(repos['edges'])
        if not repos['edges'] or not repos['pageInfo']['hasNextPage'] or not repos['pageInfo']['endCursor']:
            break
        cursor = repos['pageInfo']['endCursor']
    return cache_builder(edges, comment_size, force_cache)


def cache_builder(edges, comment_size, force_cache, loc_add=0, loc_del=0):
    """
    Checks each repository in edges to see if it has been updated since the last time it was cached
    If it has, run recursive_loc on that repository to update the LOC count
    """
    filename = 'cache/'+hashlib.sha256(USER_NAME.encode('utf-8')).hexdigest()+'.txt' # Create a unique filename for each user
    try:
        with open(filename, 'r') as f:
            raw_data = f.readlines()
    except FileNotFoundError: # If the cache file doesn't exist, create it
        raw_data = []
        if comment_size > 0:
            for _ in range(comment_size):
                raw_data.append('This line is a comment block. Write whatever you want here.\n')
        with open(filename, 'w') as f:
            f.writelines(raw_data)

    cache_comment = [line if line.endswith('\n') else line + '\n' for line in raw_data[:comment_size]]
    if len(cache_comment) < comment_size:
        cache_comment.extend(['This line is a comment block. Write whatever you want here.\n'] * (comment_size - len(cache_comment)))

    cached_entries = {}
    if not force_cache:
        for line in raw_data[comment_size:]:
            parts = line.split()
            if len(parts) == 5:
                cached_entries[parts[0]] = line if line.endswith('\n') else line + '\n'

    cached = bool(cached_entries) and not force_cache
    data = []
    for edge in edges:
        repo_hash = hashlib.sha256(edge['node']['nameWithOwner'].encode('utf-8')).hexdigest()
        if repo_hash in cached_entries:
            data.append(cached_entries[repo_hash])
        else:
            data.append(f'{repo_hash} 0 0 0 0\n')

    for index, edge in enumerate(edges):
        repo_hash = hashlib.sha256(edge['node']['nameWithOwner'].encode('utf-8')).hexdigest()
        default_branch = edge['node'].get('defaultBranchRef')
        if default_branch is None or not default_branch.get('target') or 'history' not in default_branch['target']:
            data[index] = f'{repo_hash} 0 0 0 0\n'
            continue
        remote_commits = default_branch['target']['history']['totalCount']
        cached_commits = int(data[index].split()[1])
        if cached_commits != remote_commits:
            owner, repo_name = edge['node']['nameWithOwner'].split('/')
            loc = recursive_loc(owner, repo_name, data, cache_comment)
            data[index] = f'{repo_hash} {remote_commits} {loc[2]} {loc[0]} {loc[1]}\n'

    with open(filename, 'w') as f:
        f.writelines(cache_comment)
        f.writelines(data)
    for line in data:
        loc = line.split()
        loc_add += int(loc[3])
        loc_del += int(loc[4])
    return [loc_add, loc_del, loc_add - loc_del, cached]


def add_archive():
    """
    Several repositories I have contributed to have since been deleted.
    This function adds them using their last known data
    """
    with open('cache/repository_archive.txt', 'r') as f:
        data = f.readlines()
    old_data = data
    data = data[7:len(data)-3] # remove the comment block    
    added_loc, deleted_loc, added_commits = 0, 0, 0
    contributed_repos = len(data)
    for line in data:
        repo_hash, total_commits, my_commits, *loc = line.split()
        added_loc += int(loc[0])
        deleted_loc += int(loc[1])
        if (my_commits.isdigit()): added_commits += int(my_commits)
    added_commits += int(old_data[-1].split()[4][:-1])
    return [added_loc, deleted_loc, added_loc - deleted_loc, added_commits, contributed_repos]

def force_close_file(data, cache_comment):
    """
    Forces the file to close, preserving whatever data was written to it
    This is needed because if this function is called, the program would've crashed before the file is properly saved and closed
    """
    filename = 'cache/'+hashlib.sha256(USER_NAME.encode('utf-8')).hexdigest()+'.txt'
    with open(filename, 'w') as f:
        f.writelines(cache_comment)
        f.writelines(data)
    print('There was an error while writing to the cache file. The file,', filename, 'has had the partial data saved and closed.')


def stars_counter(data):
    """
    Count total stars in repositories owned by me
    """
    total_stars = 0
    for node in data: total_stars += node['node']['stargazers']['totalCount']
    return total_stars


def svg_overwrite(filename, age_data, commit_data, star_data, repo_data, contrib_data, follower_data, loc_data):
    """
    Parse SVG files and update elements with my age, commits, stars, repositories, and lines written
    """
    tree = etree.parse(filename)
    root = tree.getroot()
    justify_format(root, 'age_data', age_data, 55)
    justify_format(root, 'commit_data', commit_data, 23)
    justify_format(root, 'star_data', star_data, 20)
    justify_format(root, 'repo_data', repo_data, 6)
    justify_format(root, 'contrib_data', contrib_data)
    justify_format(root, 'follower_data', follower_data, 16)
    justify_format(root, 'loc_data', loc_data[2], 13)
    justify_format(root, 'loc_add', loc_data[0])
    justify_format(root, 'loc_del', loc_data[1], 7)
    tree.write(filename, encoding='utf-8', xml_declaration=True)


def justify_format(root, element_id, new_text, length=0):
    """
    Updates and formats the text of the element, and modifes the amount of dots in the previous element to justify the new text on the svg
    """
    if isinstance(new_text, int):
        new_text = f"{'{:,}'.format(new_text)}"
    new_text = str(new_text)
    find_and_replace(root, element_id, new_text)
    just_len = max(0, length - len(new_text))
    if just_len <= 2:
        dot_map = {0: '', 1: ' ', 2: '. '}
        dot_string = dot_map[just_len]
    else:
        dot_string = ' ' + ('.' * just_len) + ' '
    find_and_replace(root, f"{element_id}_dots", dot_string)


def find_and_replace(root, element_id, new_text):
    """
    Finds the element in the SVG file and replaces its text with a new value
    """
    element = root.find(f".//*[@id='{element_id}']")
    if element is not None:
        element.text = new_text


def update_readme_stats(age_data, commit_data, star_data, repo_data, contrib_data, follower_data, loc_data):
    """
    Writes the current numbers into the stats table in README.md.
    """
    table = (
        STATS_BEGIN + "\n"
        f"📦 **{repo_data}** repositories &nbsp;&nbsp;·&nbsp;&nbsp; ⭐ **{star_data}** stars received &nbsp;&nbsp;·&nbsp;&nbsp; 📝 **{commit_data:,}** commits\n\n"
        f"👥 **{follower_data}** followers &nbsp;&nbsp;·&nbsp;&nbsp; 🤝 **{contrib_data}** repositories contributed to &nbsp;&nbsp;·&nbsp;&nbsp; 📊 **{loc_data[2]}** lines of code\n"
        + STATS_END
    )
    path = 'README.md'
    with open(path, 'r', encoding='utf-8') as f:
        text = f.read()
    text = re.sub(re.escape(STATS_BEGIN) + r".*?" + re.escape(STATS_END), table, text, flags=re.DOTALL)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(text)


def commit_counter(comment_size):
    """
    Counts up my total commits, using the cache file created by cache_builder.
    """
    total_commits = 0
    filename = 'cache/'+hashlib.sha256(USER_NAME.encode('utf-8')).hexdigest()+'.txt' # Use the same filename as cache_builder
    with open(filename, 'r') as f:
        data = f.readlines()
    cache_comment = data[:comment_size] # save the comment block
    data = data[comment_size:] # remove those lines
    for line in data:
        total_commits += int(line.split()[2])
    return total_commits


def user_getter(username):
    """
    Returns the account ID and creation time of the user
    """
    query_count('user_getter')
    query = '''
    query($login: String!){
        user(login: $login) {
            id
            createdAt
        }
    }'''
    variables = {'login': username}
    payload = graphql_request(user_getter.__name__, query, variables)
    user = payload['data']['user']
    return {'id': user['id']}, user['createdAt']

def follower_getter(username):
    """
    Returns the number of followers of the user
    """
    query_count('follower_getter')
    query = '''
    query($login: String!){
        user(login: $login) {
            followers {
                totalCount
            }
        }
    }'''
    payload = graphql_request(follower_getter.__name__, query, {'login': username})
    return int(payload['data']['user']['followers']['totalCount'])


def query_count(funct_id):
    """
    Counts how many times the GitHub GraphQL API is called
    """
    global QUERY_COUNT
    QUERY_COUNT[funct_id] += 1


def perf_counter(funct, *args):
    """
    Calculates the time it takes for a function to run
    Returns the function result and the time differential
    """
    start = time.perf_counter()
    funct_return = funct(*args)
    return funct_return, time.perf_counter() - start


def formatter(query_type, difference, funct_return=False, whitespace=0):
    """
    Prints a formatted time differential
    Returns formatted result if whitespace is specified, otherwise returns raw result
    """
    print('{:<23}'.format('   ' + query_type + ':'), sep='', end='')
    print('{:>12}'.format('%.4f' % difference + ' s ')) if difference > 1 else print('{:>12}'.format('%.4f' % (difference * 1000) + ' ms'))
    if whitespace:
        return f"{'{:,}'.format(funct_return): <{whitespace}}"
    return funct_return


if __name__ == '__main__':
    """
    Andrew Grant (Andrew6rant), 2022-2025
    """
    print('Calculation times:')
    # define global variable for owner ID and calculate user's creation date
    # e.g {'id': 'MDQ6VXNlcjU3MzMxMTM0'} and 2019-11-03T21:15:07Z for username 'Andrew6rant'
    user_data, user_time = perf_counter(user_getter, USER_NAME)
    OWNER_ID, acc_date = user_data
    formatter('account data', user_time)
    age_data, age_time = perf_counter(daily_readme, datetime.datetime(2002, 7, 5))
    formatter('age calculation', age_time)
    total_loc, loc_time = perf_counter(loc_query, ['OWNER', 'COLLABORATOR', 'ORGANIZATION_MEMBER'], 7)
    formatter('LOC (cached)', loc_time) if total_loc[-1] else formatter('LOC (no cache)', loc_time)
    commit_data, commit_time = perf_counter(commit_counter, 7)
    star_data, star_time = perf_counter(graph_repos_stars, 'stars', ['OWNER'])
    repo_data, repo_time = perf_counter(graph_repos_stars, 'repos', ['OWNER'])
    contrib_data, contrib_time = perf_counter(graph_repos_stars, 'repos', ['OWNER', 'COLLABORATOR', 'ORGANIZATION_MEMBER'])
    follower_data, follower_time = perf_counter(follower_getter, USER_NAME)

    # several repositories that I've contributed to have since been deleted.
    if OWNER_ID == {'id': 'MDQ6VXNlcjU3MzMxMTM0'}: # only calculate for user Andrew6rant
        archived_data = add_archive()
        for index in range(len(total_loc)-1):
            total_loc[index] += archived_data[index]
        contrib_data += archived_data[-1]
        commit_data += int(archived_data[-2])

    for index in range(len(total_loc)-1): total_loc[index] = '{:,}'.format(total_loc[index]) # format added, deleted, and total LOC

    update_readme_stats(age_data, commit_data, star_data, repo_data, contrib_data, follower_data, total_loc[:-1])

    # move cursor to override 'Calculation times:' with 'Total function time:' and the total function time, then move cursor back
    print('\033[F\033[F\033[F\033[F\033[F\033[F\033[F\033[F',
        '{:<21}'.format('Total function time:'), '{:>11}'.format('%.4f' % (user_time + age_time + loc_time + commit_time + star_time + repo_time + contrib_time + follower_time)),
        ' s \033[E\033[E\033[E\033[E\033[E\033[E\033[E\033[E', sep='')

    print('Total GitHub GraphQL API calls:', '{:>3}'.format(sum(QUERY_COUNT.values())))
    for funct_name, count in QUERY_COUNT.items(): print('{:<28}'.format('   ' + funct_name + ':'), '{:>6}'.format(count))