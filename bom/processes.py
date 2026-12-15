"""Manufacturing stages carried by BOM descriptions, with source evidence."""
import re
from bom.reader import plain,normalized


def process_tags(description):
    """Only recognized operations in parentheses are stages; sizes are not."""
    aliases=[('cut_laser','Cắt laser',r'\bcat\s+la[sz]er\b'),
             ('welding','Hàn gò',r'\bhan(?:\s+(?:go|laser|tig|co2))?\b'),
             ('bending','Chấn/uốn',r'\b(?:chan|uon|bao\s+chan)(?:\s+gap)?\b'),
             ('machining','Gia công',r'\b(?:gia\s+cong|tien|phay|khoan(?:\s+la)?|la|chat|taro)\b'),
             ('grinding','Nhám',r'\b(?:nham(?:\s+(?:ban\s+cat|tay|tru))?|bui\s+nhui(?:\s+ban\s+cat)?|rung\s+da)\b'),
             ('painting','Sơn',r'\b(?:son(?:\s+[\w ."/-]+)?|std(?:\s+den|\s+tinh\s+dien)?)\b'),
             ('plating','Xi/mạ',r'\b(?:xi|ma)(?:\s+den|\s+\d+\s+mau)?\b'),
             ('assembly','Lắp ráp',r'\blap\s+rap\b'),
             ('purchasing','Mua hàng',r'\bmua\s+hang\b')]
    result=[]
    for match in re.finditer(r'\(([^()]*)\)',plain(description)):
        value=normalized(match.group(1))
        for key,label,pattern in aliases:
            if re.search(pattern,value):
                if not any(t['id']==key for t in result):
                    result.append(dict(id=key,label=label,source_text=match.group(0)))
    return result


def process_groups(tables,table_sheets):
    groups=[]
    for table in tables:
        if table.get('bom',{}).get('status')!='verified_template':continue
        stages={}
        for row in table['bom']['rows']:
            for tag in process_tags(row.get('description','')):
                stage=stages.setdefault(tag['id'],dict(id=f"{table['ref']}:{tag['id']}",stage_id=tag['id'],label=tag['label'],
                      table_ref=table['ref'],sheet_ids=table_sheets.get(table['ref'],[]),members=[]))
                cell=row.get('cells',{}).get('description',{})
                stage['members'].append(dict(part_code=row['part_code'].strip(),part_number=row['part_number'],
                       description=row.get('description',''),process_text=tag['source_text'],cell_index=cell.get('index'),
                       evidence_refs=[table['ref']]+([cell['mirror_ref']] if cell.get('mirror_ref') else [])))
        groups.extend(stages.values())
    return groups
