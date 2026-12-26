"""Read only the fields used for stable selection. Never accept partial results."""
import json
import re
import subprocess

QUERY = """query {
  repository(owner:"openai",name:"codex") {
    releases(first:100,orderBy:{field:CREATED_AT,direction:DESC}) {
      totalCount nodes { tagName isDraft isPrerelease }
    }
  }
}"""


class Interrupted(ValueError):
    pass


def listing(gh='gh'):
    try:
        result = subprocess.run([gh, 'api', 'graphql', '-f', 'query=' + QUERY],
                                capture_output=True, text=True, timeout=20)
    except subprocess.TimeoutExpired as exc:
        raise Interrupted('release query timeout') from exc
    if result.returncode:
        if re.fullmatch(r'stream error: stream ID [0-9]+; CANCEL; received from peer',
                        result.stderr.strip()) or re.search(r'\(HTTP 50[0234]\)\s*$', result.stderr):
            raise Interrupted('release query interrupted')
        raise ValueError('release query failed')
    data = json.loads(result.stdout)
    try:
        if 'errors' in data:
            raise ValueError('partial release query')
        connection = data['data']['repository']['releases']
        nodes = connection['nodes']
        count = connection['totalCount']
        if (type(count) is not int or count < 0 or not isinstance(nodes, list)
                or len(nodes) != min(100, count)):
            raise ValueError('incomplete release listing')
        releases = []
        for node in nodes:
            if (not isinstance(node['tagName'], str) or not node['tagName']
                    or type(node['isDraft']) is not bool or type(node['isPrerelease']) is not bool):
                raise ValueError('invalid release entry')
            releases.append(dict(tag_name=node['tagName'], draft=node['isDraft'],
                                 prerelease=node['isPrerelease']))
        return releases
    except (KeyError, TypeError) as exc:
        raise ValueError('invalid release query') from exc
